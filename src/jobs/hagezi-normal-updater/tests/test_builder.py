import json
import shutil
import subprocess
from dataclasses import replace
import sys
from pathlib import Path

import pytest

from click.testing import CliRunner

from sentrypi_hagezi_normal_updater import builder as lists
from sentrypi_hagezi_normal_updater.cli import main
from sentrypi_common.config import ListsConfig


def test_parse_strips_comments_wildcards_and_case():
    parsed = lists.parse_domains([
        "# HaGeZi header",
        "",
        "Ads.Example.COM",
        "*.tracker.net  # trailing comment",
        ".lead.org",
        "bücher.de",
        "not a domain",
        "localhost",
    ])
    assert parsed.domains == {"ads.example.com", "tracker.net", "lead.org", "xn--bcher-kva.de"}
    assert parsed.total == 6
    assert [line for _, line in parsed.invalid] == ["not a domain", "localhost"]


def test_remove_overlaps_keeps_only_parents():
    out = lists.remove_overlaps([
        "a.example.com", "example.com", "b.a.example.com", "other.net", "x.other.net.au", "net.au",
    ])
    assert out == ["net.au", "example.com", "other.net"]


def test_remove_overlaps_does_not_confuse_suffixes():
    # "badexample.com" is not a subdomain of "example.com".
    assert lists.remove_overlaps(["example.com", "badexample.com"]) == ["badexample.com", "example.com"]


def test_squid_lines_dot_and_empty_placeholder():
    assert lists.squid_lines(["b.com", "a.com"]) == [".a.com", ".b.com"]
    assert lists.squid_lines([]) == [".invalid"]


def test_parse_ips_accepts_addresses_and_ranges_and_merges():
    parsed = lists.parse_ips([
        "# mine",
        "203.0.113.7",
        "198.51.100.0/24   # a whole range",
        "198.51.100.9",
        "198.51.100.77/24",
        "2001:db8::1",
        "[2001:db8::2]",
        "example.com",
        "300.1.2.3",
    ])
    assert lists.ip_lines(parsed.networks) == ["198.51.100.0/24", "203.0.113.7", "2001:db8::1", "2001:db8::2"]
    assert [line for _, line in parsed.invalid] == ["example.com", "300.1.2.3"]


def test_ip_lines_empty_placeholder():
    assert lists.ip_lines([]) == ["192.0.2.255"]


def make_feed(n: int, extra: list[str] = ()) -> str:
    return "# feed\n" + "\n".join(f"ads{i}.example{i % 7}.com" for i in range(n)) + "\n" + "\n".join(extra) + "\n"


class MockSquid:
    def __init__(self, parse_ok: bool = True, reconfigure_ok: bool = True):
        self.calls: list[list[str]] = []
        self.parse_ok = parse_ok
        self.reconfigure_ok = reconfigure_ok

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        rc = 0
        if cmd[1:] == ["-k", "parse"]:
            rc = 0 if self.parse_ok else 1
        if cmd[1:] == ["-k", "reconfigure"]:
            rc = 0 if self.reconfigure_ok else 1
        return subprocess.CompletedProcess(cmd, rc, "", "" if rc == 0 else "FATAL: bad acl")


@pytest.fixture
def setup(tmp_path):
    src, out, state = tmp_path / "src", tmp_path / "out", tmp_path / "state"
    src.mkdir()
    cfg = ListsConfig(
        source_dir=str(src), output_dir=str(out), state_dir=str(state),
        feed_url="https://feed.invalid/list.txt", feed_min_lines=10, feed_max_lines=1000,
        feed_max_invalid_fraction=0.01, squid_bin="squid", change_log=str(tmp_path / "changes.jsonl"),
    )
    return cfg, src, out, state, tmp_path


def fetcher(text: str | None):
    def fetch(url, dest: Path):
        if text is None:
            raise OSError("network down")
        dest.write_text(text)
    return fetch


def read(path: Path) -> list[str]:
    return path.read_text().splitlines()


def test_build_writes_all_three_and_reloads(setup):
    cfg, src, out, state, _ = setup
    (src / "allow.txt").write_text("# mine\nbank.example\nlogin.bank.example\n")
    (src / "block.txt").write_text("games.example\n")
    squid = MockSquid()
    rc = lists.Builder(cfg, fetch=fetcher(make_feed(50, ["example3.com"])), run=squid).build()
    assert rc == 0
    assert read(out / "allow.squid") == [".bank.example"]
    assert read(out / "block.squid") == [".games.example"]
    feed = read(out / "feed.squid")
    assert ".example3.com" in feed
    assert not any(line.endswith(".example3.com") and line != ".example3.com" for line in feed)
    assert squid.calls == [["squid", "-k", "parse"], ["squid", "-k", "reconfigure"]]
    assert (state / "feed.txt").exists()
    assert not list(out.glob("*.old")) and not list(out.glob("*.new"))


def test_build_writes_ip_allow_list_and_bare_ip_mode(setup):
    cfg, src, out, _, tmp = setup
    (src / "allow-ip.txt").write_text("203.0.113.7\nnot an address\n")
    assert lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build() == 0
    assert read(out / "allow-ip.squid") == ["203.0.113.7"]
    assert read(out / "bare-ip-block.squid") == ["192.0.2.255"]
    block = lists.Builder(replace(cfg, bare_ip="block"), fetch=fetcher(make_feed(30)), run=MockSquid())
    assert block.build() == 0
    assert read(out / "bare-ip-block.squid") == ["all"]
    entries = [json.loads(line) for line in read(tmp / "changes.jsonl")]
    assert ("allow-ip", ["203.0.113.7"], []) in [(e["list"], e["added"], e["removed"]) for e in entries]


def test_rejected_bare_ip_mode_goes_back(setup):
    cfg, _, out, _, _ = setup
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()
    rc = lists.Builder(replace(cfg, bare_ip="block"), fetch=fetcher(make_feed(30)),
                       run=MockSquid(parse_ok=False)).build()
    assert rc == 1
    assert read(out / "bare-ip-block.squid") == ["192.0.2.255"]
    assert read(out / "allow-ip.squid") == ["192.0.2.255"]


@pytest.mark.parametrize("deleted", ["file", "folder"])
def test_rebuild_restores_block_mode_after_deletion(setup, deleted):
    cfg, _, out, _, _ = setup
    cfg = replace(cfg, bare_ip="block")
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()
    if deleted == "file":
        (out / "bare-ip-block.squid").unlink()
    else:
        shutil.rmtree(out)
    assert lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build() == 0
    assert read(out / "bare-ip-block.squid") == ["all"]


def test_leftover_bare_ip_conf_stays_for_an_older_squid_conf(setup):
    cfg, _, out, _, _ = setup
    out.mkdir()
    (out / "bare-ip.conf").write_text("http_access deny ip_literal\n")
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()
    assert read(out / "bare-ip.conf") == ["http_access deny ip_literal"]


def test_missing_own_lists_become_placeholder(setup):
    cfg, _, out, _, _ = setup
    lists.Builder(cfg, fetch=fetcher(make_feed(20)), run=MockSquid()).build()
    assert read(out / "allow.squid") == [".invalid"]
    assert read(out / "block.squid") == [".invalid"]


def test_bad_feed_keeps_last_good_copy(setup):
    cfg, _, out, state, _ = setup
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()
    good = read(out / "feed.squid")
    # Too short, then lots of junk, then a network failure: each time the last good copy wins.
    for bad in (make_feed(3), make_feed(30, ["<html>"] * 10), None):
        assert lists.Builder(cfg, fetch=fetcher(bad), run=MockSquid()).build() == 0
        assert read(out / "feed.squid") == good
    assert not list(state.glob("*.download"))


def test_no_feed_ever_leaves_existing_feed_alone(setup):
    cfg, _, out, _, _ = setup
    out.mkdir()
    (out / "feed.squid").write_text(".kept.example\n")
    lists.Builder(cfg, fetch=fetcher(None), run=MockSquid()).build()
    assert read(out / "feed.squid") == [".kept.example"]


def test_no_feed_and_no_file_gets_placeholder(setup):
    cfg, _, out, _, _ = setup
    lists.Builder(cfg, fetch=fetcher(None), run=MockSquid()).build()
    assert read(out / "feed.squid") == [".invalid"]


def test_offline_uses_last_good_without_fetching(setup):
    cfg, _, out, _, _ = setup
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()

    def no_fetch(url, dest):
        raise AssertionError("should not download")

    assert lists.Builder(cfg, fetch=no_fetch, run=MockSquid()).build(download=False) == 0
    assert len(read(out / "feed.squid")) > 1


def test_squid_rejects_lists_restores_old_ones(setup):
    cfg, src, out, _, _ = setup
    (src / "block.txt").write_text("old.example\n")
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()
    (src / "block.txt").write_text("new.example\n")
    squid = MockSquid(parse_ok=False)
    assert lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=squid).build() == 1
    assert read(out / "block.squid") == [".old.example"]
    assert ["squid", "-k", "reconfigure"] not in squid.calls
    assert not list(out.glob("*.old")) and not list(out.glob("*.new"))


def test_first_run_rejected_removes_new_files(setup):
    cfg, _, out, _, _ = setup
    assert lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid(parse_ok=False)).build() == 1
    assert not list(out.glob("*.squid"))


def test_restart_mode(setup):
    cfg, *_ = setup
    from dataclasses import replace
    squid = MockSquid()
    lists.Builder(replace(cfg, reload="restart"), fetch=fetcher(make_feed(30)), run=squid).build()
    assert squid.calls == [["squid", "-k", "parse"], ["systemctl", "restart", "squid"]]


def test_failed_reconfigure_falls_back_to_restart(setup):
    cfg, *_ = setup
    squid = MockSquid(reconfigure_ok=False)
    assert lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=squid).build() == 0
    assert squid.calls[-2:] == [["squid", "-k", "reconfigure"], ["systemctl", "restart", "squid"]]


def test_no_reload_runs_no_squid(setup):
    cfg, _, out, _, _ = setup
    squid = MockSquid()
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=squid).build(reload=False)
    assert squid.calls == []
    assert (out / "feed.squid").exists()


def test_change_log_records_own_list_edits(setup):
    cfg, src, _, _, tmp = setup
    (src / "block.txt").write_text("a.example\nb.example\n")
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()
    (src / "block.txt").write_text("b.example\nc.example\n")
    lists.Builder(cfg, fetch=fetcher(make_feed(30)), run=MockSquid()).build()
    entries = [json.loads(line) for line in read(tmp / "changes.jsonl")]
    assert [(e["list"], e["added"], e["removed"]) for e in entries] == [
        ("block", ["a.example", "b.example"], []),
        ("block", ["c.example"], ["a.example"]),
    ]


def test_fetch_refuses_plain_http(tmp_path):
    with pytest.raises(ValueError):
        lists.fetch_feed("http://example.com/list.txt", tmp_path / "x")


def test_cli_lists_with_mock_squid_binary(tmp_path):
    src, out, state = tmp_path / "src", tmp_path / "out", tmp_path / "state"
    src.mkdir()
    (src / "block.txt").write_text("games.example\nwww.games.example\n")
    log = tmp_path / "squid-calls.txt"
    squid = tmp_path / "squid"
    squid.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
    squid.chmod(0o755)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[lists]\n"
        f'source_dir = "{src}"\noutput_dir = "{out}"\nstate_dir = "{state}"\n'
        f'squid_bin = "{squid}"\nchange_log = ""\n'
    )
    r = CliRunner().invoke(main, ["--config", str(cfg), "--offline"])
    assert r.exit_code == 0, r.output
    assert read(out / "block.squid") == [".games.example"]
    assert read(log) == ["-k parse", "-k reconfigure"]


def test_cli_reports_a_bad_config(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("[lists]\nnot_a_setting = 1\n")
    r = CliRunner().invoke(main, ["--config", str(cfg)])
    assert r.exit_code == 1
    assert "not_a_setting" in r.output
