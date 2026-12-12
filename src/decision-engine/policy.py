"""The thresholds table: turn Jev's probabilities into allow or block.

Start strict about blocking, because a wrongly blocked update or login domain breaks
apps in ways that are hard to trace at home. Rules are checked in order; first match wins.

| Rule                                              | Result                          |
|---------------------------------------------------|---------------------------------|
| P(infrastructure) >= 0.5 and P(risk 3) < 0.9      | Allow, whatever else Jev says   |
| P(risk 3) >= 0.7                                  | Block                           |
| P(category is a blocked category) >= 0.8          | Block                           |
| block noul >= 0.85                                | Block                           |
| block noul between 0.5 and 0.85                   | Allow as uncertain, cache 1 hour|
| anything else                                     | Allow                           |
"""

from dataclasses import dataclass, field

from sentrypi_common.config import CacheConfig, PolicyConfig
from sentrypi_decision_engine.decision import Decision

CATEGORY_REASONS = {
    "malware_phishing": "Malware, phishing or a scam",
    "ads_tracking": "Advertising or tracking",
    "adult": "Adult content",
    "gambling": "Gambling",
    "general": "Ordinary website",
    "infrastructure": "Infrastructure that apps depend on",
}


@dataclass(frozen=True)
class JevAnswer:
    """What Jev said about one host, independent of the SDK's types."""

    # Probability of each category label.
    category: dict[str, float]
    # Probability of each risk level, 0 (reputable) to 3 (very likely malicious).
    risk: dict[int, float]
    # Probability that this household's policy says to block the host.
    block: float
    model: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    # Cost in the provider's currency, when the provider reports it (OpenRouter does).
    cost: float | None = None
    extra: dict = field(default_factory=dict)

    @property
    def top_risk(self) -> float:
        return self.risk.get(max(self.risk), 0.0) if self.risk else 0.0

    @property
    def top_category(self) -> str:
        return max(self.category, key=self.category.get) if self.category else ""


def _p(x: float) -> str:
    return f"{x:.2f}"


class Policy:
    def __init__(self, policy: PolicyConfig, cache: CacheConfig) -> None:
        self.cfg = policy
        self.ttl = cache

    def apply(self, host: str, a: JevAnswer) -> Decision:
        c, t = self.cfg, self.ttl
        p_infra = a.category.get("infrastructure", 0.0)
        p_risk3 = a.top_risk
        blocked = {k: v for k, v in a.category.items() if k in c.blocked_categories}
        p_blocked = sum(blocked.values())

        def make(verdict, reason, tag_p, ttl, rule, label=None):
            label = label or ("block" if verdict == "block" else "allow")
            return Decision(host, verdict, "jev", reason, f"jev:{label}:{_p(tag_p)}", ttl, rule)

        if p_infra >= c.infra_allow and p_risk3 < c.infra_risk_veto:
            return make("allow", CATEGORY_REASONS["infrastructure"], p_infra, t.ttl_allow, "infrastructure")
        if p_risk3 >= c.risk_block:
            return make("block", CATEGORY_REASONS["malware_phishing"], p_risk3, t.ttl_block, "risk")
        if blocked and p_blocked >= c.category_block:
            top = max(blocked, key=blocked.get)
            reason = CATEGORY_REASONS.get(top, top)
            return make("block", reason, p_blocked, t.ttl_block, "category")
        if a.block >= c.noul_block:
            top = a.top_category
            reason = CATEGORY_REASONS.get(top) if top in c.blocked_categories else None
            return make("block", reason or "Blocked by the household policy", a.block, t.ttl_block, "policy")
        if a.block >= c.noul_uncertain:
            return make("allow", "Allowed for now, not sure", a.block, t.ttl_uncertain, "uncertain", "uncertain")
        return make("allow", CATEGORY_REASONS.get(a.top_category, "Allowed"), 1 - a.block, t.ttl_allow, "default")
