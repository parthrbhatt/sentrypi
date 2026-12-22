import pytest

from sentrypi_common.normalise import normalise
from sentrypi_decision_engine.lexical import entropy, features


def test_ordinary_domain():
    assert features(normalise("www.google.com")) == {
        "punycode": False,
        "subdomain_depth": 1,
        "host_length": 14,
        "domain_entropy": 1.92,
        "max_label_entropy": 1.92,
        "domain_digit_ratio": 0.0,
        "domain_hyphens": 0,
    }


def test_look_alike_with_digits_and_hyphens_under_a_multi_label_suffix():
    f = features(normalise("login.paypa1-account.co.uk"))
    assert f["subdomain_depth"] == 1
    assert f["domain_digit_ratio"] == 0.07
    assert f["domain_hyphens"] == 1


def test_punycode_is_flagged_and_measured_in_unicode():
    f = features(normalise("pаypal.com"))
    assert f["punycode"] is True
    assert f["domain_hyphens"] == 0
    assert f["domain_digit_ratio"] == 0.0
    assert f["host_length"] == len("xn--pypal-4ve.com")


def test_punycode_in_the_tld_is_flagged():
    assert features(normalise("example.xn--p1ai"))["punycode"] is True


def test_deep_subdomains():
    f = features(normalise("a.b.c.d.example.org"))
    assert f["subdomain_depth"] == 4
    assert f["host_length"] == 19


def test_random_subdomain_shows_in_max_label_entropy_only():
    f = features(normalise("x7kq9z2mwp4v.example.com"))
    assert f["domain_entropy"] == 2.52
    assert f["max_label_entropy"] == 3.58


def test_random_registered_label_scores_higher_than_a_word():
    assert features(normalise("qx7k9zj2mwv.net"))["domain_entropy"] > features(normalise("weather.net"))["domain_entropy"]


def test_private_suffix_counts_as_the_suffix():
    f = features(normalise("my-blog.github.io"))
    assert (f["subdomain_depth"], f["domain_hyphens"]) == (0, 1)


@pytest.mark.parametrize(
    ("text", "bits"),
    [("", 0.0), ("aaaa", 0.0), ("ab", 1.0), ("abcd", 2.0), ("google", 1.92)],
)
def test_entropy(text, bits):
    assert entropy(text) == bits
