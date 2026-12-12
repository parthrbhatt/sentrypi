import pytest

from sentrypi_common.normalise import normalise, to_ascii


@pytest.mark.parametrize(
    ("raw", "name", "registrable", "tld"),
    [
        ("www.Example.COM", "www.example.com", "example.com", "com"),
        ("example.com.", "example.com", "example.com", "com"),
        ("cdn.example.co.uk:443", "cdn.example.co.uk", "example.co.uk", "co.uk"),
        ("login-secure.paypa1-account.com", "login-secure.paypa1-account.com", "paypa1-account.com", "com"),
        ("bücher.de", "xn--bcher-kva.de", "xn--bcher-kva.de", "de"),
        ("_dmarc.example.org", "_dmarc.example.org", "example.org", "org"),
    ],
)
def test_normalise(raw, name, registrable, tld):
    h = normalise(raw)
    assert (h.name, h.registrable, h.tld, h.is_ip) == (name, registrable, tld, False)


@pytest.mark.parametrize(("raw", "ip"), [("1.2.3.4", "1.2.3.4"), ("1.2.3.4:443", "1.2.3.4"), ("[2001:DB8::1]:443", "2001:db8::1"), ("2001:db8::1", "2001:db8::1")])
def test_ip_literals(raw, ip):
    h = normalise(raw)
    assert h.is_ip and h.name == ip


@pytest.mark.parametrize("raw", ["", "-", "localhost", "bad..example.com", "-x.example.com", "a b.com", "example.com:http", "x" * 64 + ".com", "[::1"])
def test_bad_hosts(raw):
    with pytest.raises(ValueError):
        normalise(raw)


def test_to_ascii_lowercases_and_strips():
    assert to_ascii(" Ads.Example.NET. ") == "ads.example.net"
