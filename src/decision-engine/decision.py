"""The answer to "allow or block this domain?"."""

from dataclasses import asdict, dataclass
from typing import Literal

Verdict = Literal["allow", "block"]


@dataclass(frozen=True, slots=True)
class Decision:
    domain: str
    verdict: Verdict
    # Where the answer came from: "jev", "list", "ip" or "failopen".
    source: str
    reason: str
    # Short tag for Squid's access log, e.g. "jev:block:0.93" or "failopen:timeout".
    tag: str
    ttl_seconds: int
    # Which policy rule fired, for the decision log.
    rule: str = ""

    @property
    def is_failopen(self) -> bool:
        return self.source == "failopen"

    def as_json(self, cached: bool = False) -> dict:
        d = asdict(self)
        d["cached"] = cached
        return d


def failopen(domain: str, reason: str, ttl: int = 30) -> Decision:
    return Decision(
        domain=domain,
        verdict="allow",
        source="failopen",
        reason="No AI decision was available, so it was allowed",
        tag=f"failopen:{reason}",
        ttl_seconds=ttl,
        rule="failopen",
    )
