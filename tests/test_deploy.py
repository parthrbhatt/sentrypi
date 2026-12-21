"""Checks that the files in deploy/ agree with the code and with each other."""

import glob
import re
from pathlib import Path

import pytest

from sentrypi_common import config

DEPLOY = Path(__file__).parent.parent / "deploy"


def bare_ip_include() -> str:
    (line,) = [line for line in (DEPLOY / "squid" / "squid.conf").read_text().splitlines()
               if line.startswith("include ")]
    return line


def test_example_config_loads_and_matches_defaults():
    cfg = config.load(DEPLOY / "config.example.toml")
    defaults = config.Config()
    # Only the block page address differs from the built-in defaults.
    assert cfg.listen.block_page == "192.168.4.2:8080"
    assert config.dataclasses.replace(cfg, listen=defaults.listen) == defaults


def test_secrets_example_holds_only_placeholders():
    for line in (DEPLOY / "secrets.env.example").read_text().splitlines():
        if line and not line.startswith("#"):
            assert line.split("=", 1)[1].endswith("REPLACE_ME")


def test_squid_conf_uses_the_built_lists_and_the_helper():
    conf = (DEPLOY / "squid" / "squid.conf").read_text()
    for name in ("allow", "block", "feed", "allow-ip"):
        assert f'"/etc/squid/sentrypi/{name}.squid"' in conf
    assert "/opt/sentrypi/.venv/bin/sentrypi-squid-enforcer --service http://127.0.0.1:8080" in conf


def test_access_log_ends_with_the_helpers_request_id():
    conf = (DEPLOY / "squid" / "squid.conf").read_text()
    (gw,) = [line for line in conf.splitlines() if line.startswith("logformat gw ")]
    fields = gw.split()[2:]
    assert fields[6:] == ["%>rd", "%ea", "%note{req_id}"]
    (acl,) = [line for line in conf.split("\n\n") if line.startswith("# ---- AI decision")]
    assert "req_id" not in acl and "%note" not in acl


def test_no_end_of_line_comments_in_squid_or_systemd_files():
    files = [DEPLOY / "squid" / "squid.conf", *(DEPLOY / "systemd").iterdir()]
    for path in files:
        for line in path.read_text().splitlines():
            assert not re.search(r"\S\s+#", line), f"{path.name}: {line}"


def test_deploy_files_name_commands_that_exist():
    import tomllib

    root = DEPLOY.parent
    members = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["uv"]["workspace"]["members"]
    scripts = set()
    for member in members:
        scripts |= set(tomllib.loads((root / member / "pyproject.toml").read_text())["project"].get("scripts", {}))
    files = [DEPLOY / "squid" / "squid.conf", *(DEPLOY / "systemd").iterdir(), root / "README.md"]
    used = {cmd for path in files for cmd in re.findall(r"/opt/sentrypi/\.venv/bin/([\w-]+)", path.read_text())}
    assert used and used <= scripts, used - scripts


def test_bare_ip_rule_names_match_squid_conf():
    from sentrypi_hagezi_normal_updater.builder import BARE_IP_CONF

    conf = (DEPLOY / "squid" / "squid.conf").read_text()
    lines = conf.splitlines()
    assert "acl ip_literal dstdom_regex" in conf and "deny_info" in conf and "blocked/ip?d=%H ip_literal" in conf
    # The included rule comes after the IP allow rule and before the blocklists and Jev.
    order = [lines.index(x) for x in ("http_access allow localnet ip_literal my_allow_ip",
                                       bare_ip_include(),
                                       "http_access deny my_block", "http_access deny ai_blocked")]
    assert order == sorted(order)
    assert [line for line in BARE_IP_CONF["block"] if not line.startswith("#")] == ["http_access deny ip_literal"]
    assert all(line.startswith("#") for line in BARE_IP_CONF["log"])


def test_bare_ip_include_is_one_pattern_under_etc_squid():
    # Squid stops if any pattern on an include line matches no file.
    pattern = bare_ip_include().removeprefix("include ")
    assert " " not in pattern
    assert pattern.startswith("/etc/squid/")
    assert f"{config.ListsConfig().output_dir}/" == "/etc/squid/sentrypi/"


# Files the include must never read: Squid's own, an admin's, dpkg's and the builder's.
ETC_SQUID_OTHER_FILES = [
    "squid.conf",
    "errorpage.css",
    "conf.d/other.conf",
    "conf.d/delay.conf",
    "conf.d/debian-local.conf",
    "conf.d/debian.conf.dpkg-old",
    "conf.d.bak/debian.conf",
    "sentrypi.old/bare-ip.conf",
    "sentrypi-old/bare-ip.conf",
]
SENTRYPI_OTHER_FILES = [
    "sentrypi/allow.squid",
    "sentrypi/extra.conf",
    "sentrypi/bare-ip.conf.new",
    "sentrypi/bare-ip.conf.old",
]


@pytest.mark.parametrize(("sentrypi", "included"), [
    ([*SENTRYPI_OTHER_FILES, "sentrypi/bare-ip.conf"], ["conf.d/debian.conf", "sentrypi/bare-ip.conf"]),
    (SENTRYPI_OTHER_FILES, ["conf.d/debian.conf"]),
    ([], ["conf.d/debian.conf"]),
], ids=["bare-ip.conf present", "bare-ip.conf missing", "sentrypi folder missing"])
def test_bare_ip_include_matches_debian_conf_and_bare_ip_conf_only(tmp_path, sentrypi, included):
    for name in ["conf.d/debian.conf", *ETC_SQUID_OTHER_FILES, *sentrypi]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    pattern = bare_ip_include().removeprefix("include /etc/squid/")
    assert sorted(glob.glob(f"{tmp_path}/{pattern}")) == [f"{tmp_path}/{name}" for name in included]
