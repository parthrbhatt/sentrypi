"""The decision log: one JSON line per decision Jev actually made, not per request.

It's the training set and the data for tuning thresholds. The file is opened for each
line, so logrotate can move it without a signal; Jev decisions are rare enough for that.
"""

import json
import time
from typing import Any

import structlog

from sentrypi_decision_engine.decision import Decision
from sentrypi_decision_engine.policy import JevAnswer

log = structlog.get_logger(__name__)


class DecisionLog:
    def __init__(self, path: str, provider: str, policy_version: int) -> None:
        self.path = path
        self.provider = provider
        self.policy_version = policy_version
        self._warned = False

    def write(self, facts: dict[str, Any], answer: JevAnswer, decision: Decision, latency: float,
              req_id: str | None = None, late: bool = False) -> None:
        line = {
            "time": round(time.time(), 3),
            "req_id": req_id,
            "host": decision.domain,
            "facts": facts,
            "category": answer.category,
            "risk": {str(k): v for k, v in answer.risk.items()},
            "block": answer.block,
            "provider": self.provider,
            "model": answer.model,
            "latency_ms": round(latency * 1000),
            "input_tokens": answer.input_tokens,
            "output_tokens": answer.output_tokens,
            "cost": answer.cost,
            "late": late,
            "verdict": decision.verdict,
            "rule": decision.rule,
            "tag": decision.tag,
            "ttl_seconds": decision.ttl_seconds,
            "policy_version": self.policy_version,
        }
        if not self.path:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, separators=(",", ":")) + "\n")
        except OSError as e:
            if not self._warned:
                log.warning("decision log write failed", path=self.path, error=f"{type(e).__name__}: {e}")
                self._warned = True
