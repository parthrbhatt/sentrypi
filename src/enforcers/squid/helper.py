"""Squid external ACL helper: `sentrypi-squid-enforcer`.

A thin adapter: it turns Squid's line protocol into GET /v1/decide on the decision
service and always answers within the deadline, with OK (block) or ERR (allow). It never
answers BH, holds no policy and no cache, and needs no secrets.

    Squid -> helper:  <channel> <url-escaped domain>
    helper -> Squid:  <channel> OK log=jev:block:0.93 message=Ad%20tracker req_id=3f9a0c1e7b2d4a65
                      <channel> ERR log=failopen:refused req_id=0d4c8e2f9a1b3c57

Each lookup gets a request ID, sent to the engine as X-Request-ID and handed back to Squid
as req_id= so access.log, the helper's log line and the engine's agree. It never goes into
Squid's lookup input, which would defeat Squid's cache. Logs are JSON on stderr only.

Keep the imports light: Squid restarts helpers on every reload. That's why it speaks the
little HTTP it needs over asyncio streams instead of importing an HTTP library.
"""

import asyncio
import json
import secrets
import sys
import time
import urllib.parse
from collections.abc import Callable

import structlog

log = structlog.get_logger("sentrypi_squid_enforcer")

_TAG_SAFE = ":._-"


def _q(value: str, safe: str = "") -> str:
    return urllib.parse.quote(value, safe=safe)


def new_req_id() -> str:
    return secrets.token_hex(8)


def format_reply(chan: str | None, decision: dict, req_id: str) -> str:
    prefix = f"{chan} " if chan is not None else ""
    tag = _q(str(decision["tag"]), _TAG_SAFE)
    if decision["verdict"] == "block":
        return f"{prefix}OK log={tag} message={_q(str(decision.get('reason', '')))} req_id={req_id}"
    return f"{prefix}ERR log={tag} req_id={req_id}"


def failopen_reply(chan: str | None, reason: str, req_id: str) -> str:
    prefix = f"{chan} " if chan is not None else ""
    return f"{prefix}ERR log=failopen:{_q(reason, _TAG_SAFE)} req_id={req_id}"


class _HTTPStatus(Exception):
    def __init__(self, status: int) -> None:
        self.status = status


def _ms(start: float) -> float:
    return round((time.monotonic() - start) * 1000, 1)


def _reason(e: BaseException) -> str:
    if isinstance(e, _HTTPStatus):
        return f"http{e.status}"
    if isinstance(e, TimeoutError):
        return "timeout"
    if isinstance(e, ConnectionRefusedError):
        return "refused"
    if isinstance(e, (ValueError, IndexError, KeyError, TypeError, asyncio.IncompleteReadError,
                      asyncio.LimitOverrunError)):
        return "badreply"
    return type(e).__name__


async def _read_chunked(reader: asyncio.StreamReader) -> bytes:
    body = b""
    while size := int((await reader.readline()).split(b";")[0], 16):
        body += await reader.readexactly(size)
        await reader.readline()
    return body


async def http_get(host: str, port: int, target: str, host_header: str, req_id: str) -> tuple[int, bytes]:
    """One HTTP/1.1 GET on a fresh connection. Returns the status and the body."""
    reader, writer = await asyncio.open_connection(host, port)
    try:
        writer.write(
            f"GET {target} HTTP/1.1\r\nHost: {host_header}\r\nX-Request-ID: {req_id}\r\n"
            "Accept: application/json\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        status = int(head[0].split()[1])
        headers = {}
        for line in head[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        if "content-length" in headers:
            body = await reader.readexactly(int(headers["content-length"]))
        elif headers.get("transfer-encoding", "").lower() == "chunked":
            body = await _read_chunked(reader)
        else:
            body = await reader.read()
        return status, body
    finally:
        writer.close()


def parse_line(line: str) -> tuple[str | None, str]:
    """Split a request into channel ID and URL-unescaped domain."""
    parts = line.split()
    if not parts:
        return None, ""
    if len(parts) == 1:
        # With concurrency Squid always sends a channel ID; a lone number has no value.
        return (parts[0], "") if parts[0].isdigit() else (None, urllib.parse.unquote(parts[0]))
    if parts[0].isdigit():
        return parts[0], urllib.parse.unquote(parts[1])
    return None, urllib.parse.unquote(parts[0])


class Helper:
    def __init__(self, service: str, timeout: float = 1.5, test_delay: float = 0.0,
                 write: Callable[[str], None] | None = None) -> None:
        url = urllib.parse.urlsplit(service)
        if url.scheme != "http" or not url.hostname:
            raise ValueError(f"the decision engine's address must be http://host:port, not {service!r}")
        self.host = url.hostname
        self.port = url.port or 80
        self.host_header = url.netloc
        self.path = url.path.rstrip("/") + "/v1/decide"
        self.timeout = timeout
        self.test_delay = test_delay
        self.write = write or self._stdout

    @staticmethod
    def _stdout(line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    async def answer(self, chan: str | None, domain: str) -> None:
        if self.test_delay:
            # Outside the deadline on purpose: the queue overflow test needs a really slow helper.
            await asyncio.sleep(self.test_delay)
        req_id = new_req_id()
        lookup = log.bind(req_id=req_id, domain=domain)
        if not domain:
            self.write(failopen_reply(chan, "badline", req_id))
            lookup.warning("failopen", reason="badline")
            return
        target = f"{self.path}?domain={_q(domain)}"
        start = time.monotonic()
        status = None
        try:
            async with asyncio.timeout(self.timeout):
                status, body = await http_get(self.host, self.port, target, self.host_header, req_id)
            if status != 200:
                raise _HTTPStatus(status)
            d = json.loads(body)
            reply = format_reply(chan, d, req_id)
        except Exception as e:
            self.write(failopen_reply(chan, _reason(e), req_id))
            lookup.warning("failopen", reason=_reason(e), status=status, latency_ms=_ms(start))
            return
        self.write(reply)
        lookup.debug("lookup", verdict=d["verdict"], tag=d["tag"], source=d.get("source"),
                    cached=d.get("cached"), status=status, latency_ms=_ms(start))

    async def run(self, reader: asyncio.StreamReader) -> None:
        tasks: set[asyncio.Task] = set()
        while line := await reader.readline():
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            chan, domain = parse_line(text)
            t = asyncio.create_task(self.answer(chan, domain))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
        # stdin closed: Squid is done with us. Let answers in flight finish, then exit.
        if tasks:
            await asyncio.wait(tasks, timeout=self.timeout + self.test_delay + 0.5)


async def _main(service: str, timeout: float, test_delay: float) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    await Helper(service, timeout, test_delay).run(reader)


def main(service: str, timeout: float = 1.5, test_delay: float = 0.0) -> None:
    try:
        asyncio.run(_main(service, timeout, test_delay))
    except (BrokenPipeError, KeyboardInterrupt):
        pass
