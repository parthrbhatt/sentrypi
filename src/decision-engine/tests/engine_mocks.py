"""Test doubles. Jev is always mocked: tests never call a real provider."""

import asyncio
from typing import Any

from sentrypi_common.config import Config, parse
from sentrypi_decision_engine.policy import JevAnswer


def answer(category=None, risk=None, block=0.1, model="typesafe/jev-1.14") -> JevAnswer:
    return JevAnswer(
        category=category or {"general": 0.9, "infrastructure": 0.1},
        risk=risk or {0: 0.8, 1: 0.2, 2: 0.0, 3: 0.0},
        block=block,
        model=model,
        input_tokens=400,
        output_tokens=3,
    )


ADS = answer({"ads_tracking": 0.95, "general": 0.05}, block=0.97)
SAFE = answer()


class MockJev:
    provider = "mock"

    def __init__(self, answers: dict[str, JevAnswer] | None = None, default: JevAnswer = SAFE,
                 delay: float = 0.0, error: Exception | None = None) -> None:
        self.answers = answers or {}
        self.default = default
        self.delay = delay
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    async def ask(self, facts: dict[str, Any]) -> JevAnswer:
        self.calls.append(facts)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.answers.get(facts["host"], self.default)

    async def aclose(self) -> None:
        self.closed = True


def test_config(tmp_path, **sections) -> Config:
    """Small timings, no DNS, files under tmp_path."""
    data = {
        "jev": {"budget": 0.2, "timeout": 0.6},
        "facts": {"cname_lookup": False},
        "cache": {"path": str(tmp_path / "cache.sqlite")},
        "log": {"decisions": str(tmp_path / "decisions.jsonl")},
    }
    for name, values in sections.items():
        data.setdefault(name, {}).update(values)
    return parse(data)
