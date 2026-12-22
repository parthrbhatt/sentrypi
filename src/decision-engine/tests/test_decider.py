import asyncio
import json

from engine_mocks import ADS, MockJev, test_config as make_config

from sentrypi_decision_engine.decider import Decider
from sentrypi_decision_engine.jev import Facts


async def test_new_domain_asks_jev_then_cache_answers(tmp_path):
    jev = MockJev({"ads.example.com": ADS})
    d = Decider(make_config(tmp_path), jev)
    first, cached = await d.decide("ADS.example.com:443")
    assert (first.verdict, first.source, first.rule, cached) == ("block", "jev", "category", False)
    second, cached = await d.decide("ads.example.com")
    assert second == first and cached
    assert len(jev.calls) == 1


async def test_facts_sent_to_jev_hold_only_the_allowed_fields(tmp_path):
    jev = MockJev()
    d = Decider(make_config(tmp_path), jev)
    await d.decide("login.paypa1-account.co.uk")
    assert jev.calls[0] == {
        "host": "login.paypa1-account.co.uk",
        "registrable_domain": "paypa1-account.co.uk",
        "tld": "co.uk",
        "lexical": {
            "punycode": False,
            "subdomain_depth": 1,
            "host_length": 26,
            "domain_entropy": 3.18,
            "max_label_entropy": 3.18,
            "domain_digit_ratio": 0.07,
            "domain_hyphens": 1,
        },
        "cname_chain": [],
        "household_policy": d.cfg.policy.household_policy,
    }


async def test_slow_jev_fails_open_and_late_answer_lands_in_cache(tmp_path):
    jev = MockJev({"slow.example.com": ADS}, delay=0.35)
    d = Decider(make_config(tmp_path), jev)
    first, _ = await d.decide("slow.example.com")
    assert (first.verdict, first.tag, first.ttl_seconds) == ("allow", "failopen:timeout", 30)
    await asyncio.sleep(0.25)
    later, cached = await d.decide("slow.example.com")
    assert later.verdict == "block" and cached


async def test_jev_slower_than_its_timeout_counts_as_a_failure(tmp_path):
    jev = MockJev(delay=2.0)
    d = Decider(make_config(tmp_path), jev)
    first, _ = await d.decide("hang.example.com")
    assert first.tag == "failopen:timeout"
    await asyncio.sleep(0.5)
    assert d.metrics.jev_calls["error"] == 1


async def test_concurrent_requests_share_one_jev_call(tmp_path):
    jev = MockJev(delay=0.05)
    d = Decider(make_config(tmp_path), jev)
    results = await asyncio.gather(*(d.decide("same.example.com") for _ in range(10)))
    assert len(jev.calls) == 1
    assert {r[0].verdict for r in results} == {"allow"}


async def test_errors_fail_open_and_open_the_breaker(tmp_path):
    jev = MockJev(error=RuntimeError("boom"))
    d = Decider(make_config(tmp_path, breaker={"failures": 3}), jev)
    tags = [(await d.decide(f"d{i}.example.com"))[0].tag for i in range(5)]
    assert tags[:3] == ["failopen:RuntimeError"] * 3
    assert tags[3:] == ["failopen:breaker"] * 2
    assert len(jev.calls) == 3


async def test_no_api_key_fails_open(tmp_path):
    d = Decider(make_config(tmp_path), None)
    dec, _ = await d.decide("example.com")
    assert dec.tag == "failopen:nokey" and dec.verdict == "allow"


async def test_bad_host_and_ip(tmp_path):
    d = Decider(make_config(tmp_path), MockJev())
    bad, _ = await d.decide("-")
    assert bad.tag == "failopen:badhost"
    ip, _ = await d.decide("192.0.2.7:443")
    assert (ip.verdict, ip.tag) == ("allow", "ip-literal")


async def test_decision_log_line(tmp_path):
    cfg = make_config(tmp_path)
    d = Decider(cfg, MockJev({"ads.example.com": ADS}))
    await d.decide("ads.example.com")
    line = json.loads((tmp_path / "decisions.jsonl").read_text())
    assert line["host"] == "ads.example.com"
    assert line["verdict"] == "block" and line["rule"] == "category"
    assert line["provider"] == "openrouter" and line["model"] == "typesafe/jev-1.14"
    assert line["policy_version"] == 1 and line["input_tokens"] == 400
    assert line["category"]["ads_tracking"] == 0.95


async def test_decision_log_holds_the_facts_jev_was_sent(tmp_path):
    class Resolver:
        async def resolve(self, name, rdtype, lifetime=None):
            raise TimeoutError

    cfg = make_config(tmp_path, facts={"cname_lookup": True})
    jev = MockJev()
    d = Decider(cfg, jev, facts=Facts(cfg.facts, "p", resolver=Resolver()))
    await d.decide("www.example.com")
    line = json.loads((tmp_path / "decisions.jsonl").read_text())
    assert line["facts"] == jev.calls[0]
    assert line["facts"]["lexical"]["subdomain_depth"] == 1
    assert line["facts"]["a_records"] == line["facts"]["ns_records"] == []


async def test_aclose_closes_jev(tmp_path):
    jev = MockJev()
    d = Decider(make_config(tmp_path), jev)
    await d.aclose()
    assert jev.closed
