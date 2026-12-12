import pytest

from sentrypi_common.config import CacheConfig, PolicyConfig
from sentrypi_decision_engine.policy import JevAnswer, Policy

POLICY = Policy(PolicyConfig(), CacheConfig())


def answer(category=None, risk=None, block=0.1):
    category = category or {"general": 1.0}
    risk = risk or {0: 0.9, 1: 0.1, 2: 0.0, 3: 0.0}
    return JevAnswer(category=category, risk=risk, block=block)


def test_infrastructure_wins_over_block():
    d = POLICY.apply("cdn.example", answer({"infrastructure": 0.6, "ads_tracking": 0.4}, block=0.95))
    assert (d.verdict, d.rule, d.tag, d.ttl_seconds) == ("allow", "infrastructure", "jev:allow:0.60", 86_400)


def test_high_risk_vetoes_infrastructure():
    d = POLICY.apply("x.example", answer({"infrastructure": 0.6}, {0: 0.0, 3: 0.95}))
    assert (d.verdict, d.rule, d.ttl_seconds) == ("block", "risk", 604_800)


def test_risk_block():
    d = POLICY.apply("paypa1.example", answer(risk={0: 0.1, 1: 0.1, 2: 0.1, 3: 0.7}))
    assert d.verdict == "block" and d.rule == "risk" and d.tag == "jev:block:0.70"


def test_blocked_categories_add_up():
    d = POLICY.apply("ads.example", answer({"ads_tracking": 0.5, "malware_phishing": 0.35, "general": 0.15}))
    assert (d.verdict, d.rule, d.reason) == ("block", "category", "Advertising or tracking")


def test_noul_block_and_uncertain_and_default():
    assert POLICY.apply("a", answer(block=0.9)).rule == "policy"
    u = POLICY.apply("a", answer(block=0.6))
    assert (u.verdict, u.tag, u.ttl_seconds) == ("allow", "jev:uncertain:0.60", 3_600)
    d = POLICY.apply("a", answer(block=0.2))
    assert (d.verdict, d.rule, d.tag) == ("allow", "default", "jev:allow:0.80")


@pytest.mark.parametrize("p", [0.849, 0.5 - 1e-9])
def test_thresholds_are_strict_boundaries(p):
    assert POLICY.apply("a", answer(block=p)).verdict == "allow"


def test_thresholds_come_from_config():
    strict = Policy(PolicyConfig(noul_block=0.5, blocked_categories=("adult",)), CacheConfig(ttl_block=10))
    d = strict.apply("a", answer({"ads_tracking": 0.9}, block=0.55))
    assert (d.verdict, d.rule, d.ttl_seconds) == ("block", "policy", 10)
