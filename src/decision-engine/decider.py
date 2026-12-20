"""How a domain is decided: normalise, cache, circuit breaker, then Jev within the budget.

A new domain waits up to the budget (0.8 s) for Jev, then fails open. The Jev call keeps
going for up to its own timeout (3 s), so a late answer still reaches the cache for the
next visit. Concurrent requests for the same domain share one Jev call, which carries the
request ID of the request that started it, even when it finishes after that request.
"""

import asyncio
import time
from typing import Any

import structlog

from sentrypi_decision_engine.breaker import Breaker
from sentrypi_decision_engine.cache import DecisionCache
from sentrypi_common.config import Config
from sentrypi_decision_engine.decision import Decision, failopen
from sentrypi_decision_engine.decisionlog import DecisionLog
from sentrypi_decision_engine.jev import Facts, Jev
from sentrypi_decision_engine.metrics import Metrics
from sentrypi_common.normalise import Host, normalise
from sentrypi_decision_engine.policy import Policy

log = structlog.get_logger(__name__)


def _consume(task: asyncio.Task) -> None:
    # A late failure nobody is waiting for any more: retrieve it so asyncio doesn't warn.
    if not task.cancelled():
        task.exception()


class Decider:
    def __init__(
        self,
        cfg: Config,
        jev: Jev | None,
        *,
        cache: DecisionCache | None = None,
        breaker: Breaker | None = None,
        facts: Facts | None = None,
        decision_log: DecisionLog | None = None,
        metrics: Metrics | None = None,
    ) -> None:
        self.cfg = cfg
        self.jev = jev
        self.cache = cache or DecisionCache(cfg.cache.max_entries)
        self.breaker = breaker or Breaker(cfg.breaker.failures, cfg.breaker.cooldown)
        self.facts = facts or Facts(cfg.facts, cfg.policy.household_policy)
        self.policy = Policy(cfg.policy, cfg.cache)
        self.log = decision_log or DecisionLog(cfg.log.decisions, cfg.jev.provider, cfg.policy.version)
        self.metrics = metrics or Metrics()
        self.inflight: dict[str, asyncio.Task[Decision]] = {}

    def _failopen(self, name: str, reason: str, cache: bool = True) -> Decision:
        d = failopen(name, reason, self.cfg.cache.ttl_failopen)
        if cache:
            self.cache.put_failopen(name, d)
        return d

    async def decide(self, raw: str, req_id: str | None = None) -> tuple[Decision, bool]:
        """Returns the decision and whether it came from the cache."""
        try:
            host = normalise(raw)
        except ValueError:
            return failopen(raw.strip()[:253] or "-", "badhost", self.cfg.cache.ttl_failopen), False
        if host.is_ip:
            return Decision(host.name, "allow", "ip", "IP address, not decided in phase one",
                            "ip-literal", self.cfg.cache.ttl_uncertain, "ip-literal"), False
        name = host.name
        if (d := self.cache.get(name)) is not None:
            self.metrics.cache_hits += 1
            return d, True
        self.metrics.cache_misses += 1
        if self.jev is None:
            return self._failopen(name, "nokey", cache=False), False
        if self.breaker.is_open():
            return self._failopen(name, "breaker", cache=False), False
        task = self.inflight.get(name)
        if task is None:
            task = asyncio.create_task(self._ask_and_store(host, req_id), name=f"jev:{name}")
            self.inflight[name] = task
            task.add_done_callback(lambda t, n=name: self.inflight.pop(n, None))
            task.add_done_callback(_consume)
        try:
            async with asyncio.timeout(self.cfg.jev.budget):
                return await asyncio.shield(task), False
        except TimeoutError:
            return self._failopen(name, "timeout"), False
        except Exception as e:
            return self._failopen(name, type(e).__name__), False

    async def _ask_and_store(self, host: Host, req_id: str | None) -> Decision:
        assert self.jev is not None
        structlog.contextvars.bind_contextvars(req_id=req_id)
        start = time.monotonic()
        try:
            async with asyncio.timeout(self.cfg.jev.timeout):
                facts: dict[str, Any] = await self.facts.build(host)
                answer = await self.jev.ask(facts)
        except Exception as e:
            latency = time.monotonic() - start
            self.breaker.fail()
            self.metrics.jev(ok=False)
            log.warning("jev failed", domain=host.name, error=f"{type(e).__name__}: {e}",
                        latency_ms=round(latency * 1000, 1), late=latency > self.cfg.jev.budget)
            raise
        latency = time.monotonic() - start
        self.breaker.ok()
        self.metrics.jev(ok=True, latency=latency)
        d = self.policy.apply(host.name, answer)
        self.cache.put(host.name, d)
        late = latency > self.cfg.jev.budget
        self.log.write(facts, answer, d, latency, req_id, late)
        log.info("jev", domain=host.name, provider=self.jev.provider, model=answer.model,
                 verdict=d.verdict, rule=d.rule, tag=d.tag, latency_ms=round(latency * 1000, 1),
                 input_tokens=answer.input_tokens, output_tokens=answer.output_tokens, cost=answer.cost,
                 late=late)
        return d

    async def aclose(self) -> None:
        for task in list(self.inflight.values()):
            task.cancel()
        if self.jev is not None:
            await self.jev.aclose()
