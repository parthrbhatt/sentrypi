import pytest

from sentrypi_common import config
from sentrypi_common.config import ConfigError, parse


def test_defaults_use_openrouter():
    cfg = parse({})
    assert cfg.jev.provider == "openrouter"
    assert cfg.jev.active.base_url == "https://openrouter.ai/api"
    assert cfg.jev.active.model == "typesafe/jev-1.14"
    assert cfg.jev.active.key_env == "OPENROUTER_API_KEY"
    assert cfg.jev.budget == 0.8
    assert cfg.policy.blocked_categories == ("malware_phishing", "ads_tracking", "adult", "gambling")


def test_facts_lookups_default_on_and_old_facts_tables_still_load():
    assert (parse({}).facts.cname_lookup, parse({}).facts.dns_records) == (True, True)
    old = parse({"facts": {"cname_lookup": False, "dns_timeout": 0.2}}).facts
    assert (old.cname_lookup, old.dns_records, old.dns_timeout) == (False, True, 0.2)
    assert parse({"facts": {"dns_records": False}}).facts.dns_records is False


def test_switch_provider_is_config_only():
    cfg = parse({"jev": {"provider": "vercel"}})
    assert cfg.jev.active.base_url == "https://ai-gateway.vercel.sh/typesafe"
    assert cfg.jev.active.key_env == "AI_GATEWAY_API_KEY"


def test_override_one_provider_field_keeps_the_rest():
    cfg = parse({"jev": {"openrouter": {"model": "typesafe/jev-2"}}})
    assert cfg.jev.active.model == "typesafe/jev-2"
    assert cfg.jev.active.base_url == "https://openrouter.ai/api"


def test_unknown_provider_is_an_error():
    with pytest.raises(ConfigError, match="no \\[jev.nope\\]"):
        parse({"jev": {"provider": "nope"}})


@pytest.mark.parametrize(
    "data",
    [
        {"nope": {}},
        {"policy": {"risk_blok": 0.5}},
        {"jev": {"openrouter": {"url": "x"}}},
        {"cache": {"ttl_allow": "a day"}},
        {"facts": {"cname_lookup": 1}},
        {"facts": {"dns_records": "yes"}},
        {"lists": {"reload": "kill"}},
        {"lists": {"bare_ip": "allow"}},
    ],
)
def test_bad_config_is_rejected(data):
    with pytest.raises(ConfigError):
        parse(data)


def test_ints_are_accepted_for_floats_and_lists_become_tuples():
    cfg = parse({"jev": {"timeout": 2}, "policy": {"blocked_categories": ["adult"]}})
    assert cfg.jev.timeout == 2.0 and isinstance(cfg.jev.timeout, float)
    assert cfg.policy.blocked_categories == ("adult",)


def test_load_reads_toml(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[jev]\nprovider = "typesafe"\n[jev.typesafe]\nmodel = "jev"\n')
    cfg = config.load(p)
    assert cfg.jev.provider == "typesafe" and cfg.jev.active.model == "jev"


def test_load_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="can't read"):
        config.load(tmp_path / "missing.toml")


def mock_getaddrinfo(addresses):
    def getaddrinfo(host, port, *args, **kwargs):
        return [(0, 0, 0, "", (a, 0)) for a in addresses]

    return getaddrinfo


@pytest.mark.parametrize("api", ["127.0.0.1:8080", "[::1]:8080", "localhost:8080"])
def test_api_on_loopback_is_accepted(api, monkeypatch):
    monkeypatch.setattr(config.socket, "getaddrinfo", mock_getaddrinfo(["127.0.0.1", "::1"]))
    assert parse({"listen": {"api": api}}).listen.api == api


@pytest.mark.parametrize("api", ["0.0.0.0:8080", "[::]:8080", "192.168.1.10:8080", "sentrypi.local:8080"])
def test_api_off_loopback_is_rejected(api, monkeypatch):
    monkeypatch.setattr(config.socket, "getaddrinfo", mock_getaddrinfo(["192.168.1.10"]))
    with pytest.raises(ConfigError, match="loopback"):
        parse({"listen": {"api": api}})


def test_localhost_resolving_to_a_lan_address_is_rejected(monkeypatch):
    monkeypatch.setattr(config.socket, "getaddrinfo", mock_getaddrinfo(["127.0.0.1", "192.168.1.10"]))
    with pytest.raises(ConfigError, match="loopback"):
        parse({"listen": {"api": "localhost:8080"}})


def test_block_page_may_listen_on_the_lan():
    assert parse({"listen": {"block_page": "192.168.1.10:8080"}}).listen.block_page == "192.168.1.10:8080"


def test_bare_ip_starts_in_log_only_mode():
    assert parse({}).lists.bare_ip == "log"
    assert parse({"lists": {"bare_ip": "block"}}).lists.bare_ip == "block"
