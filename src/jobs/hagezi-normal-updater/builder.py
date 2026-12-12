"""The list builder behind `sentrypi-hagezi-normal-updater`.

Squid 3.5 to 6.x refuses to start if one dstdomain file holds both a domain and one of
its subdomains (".example.com" and ".ads.example.com"). So Squid never reads the raw
lists: this builds clean ones.

1. Download the feed (HaGeZi Normal) over HTTPS. Reject it if it has too few or too many
   entries or too many lines that aren't domain names; then the last good copy is used.
2. Lowercase, strip comments and blanks, convert to punycode, drop duplicates and any
   entry already covered by a parent domain, add the leading dot, sort.
3. Write allow.squid, block.squid and feed.squid. An empty list gets ".invalid", so Squid
   never sees an empty ACL.
4. Write allow-ip.squid from your allow-ip.txt (IP addresses and ranges), and bare-ip.conf,
   which squid.conf includes: empty in log-only mode, the rule that blocks visits by bare
   IP address when [lists] bare_ip is "block".
5. Swap them in and run `squid -k parse`; if it fails, put the old files back and stop.
6. Run `squid -k reconfigure`; if that fails, or config says so, restart Squid instead.

Changes to your own allow and block lists are logged, one JSON line per run.
"""

import ipaddress
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from sentrypi_common.config import ListsConfig
from sentrypi_common.normalise import to_ascii

log = logging.getLogger(__name__)

LISTS = ("allow", "block", "feed")
EMPTY = ".invalid"
# An empty allow-ip list gets this documentation address (RFC 5737), never on the internet,
# so Squid never sees an empty ACL.
EMPTY_IP = "192.0.2.255"
# squid.conf includes this file at the place where visits by bare IP address are blocked.
BARE_IP_CONF = {
    "log": [
        "# Written by sentrypi-hagezi-normal-updater from [lists] bare_ip in /etc/sentrypi/config.toml.",
        "# Log-only mode: visits by bare IP address are logged to bare-ip.log and not blocked.",
    ],
    "block": [
        "# Written by sentrypi-hagezi-normal-updater from [lists] bare_ip in /etc/sentrypi/config.toml.",
        "# Blocking mode: visits by bare IP address not on allow-ip.txt are refused.",
        "http_access deny ip_literal",
    ],
}
MAX_FEED_BYTES = 64 * 1024 * 1024


@dataclass
class Parsed:
    domains: set[str]
    total: int
    invalid: list[tuple[int, str]]


def parse_domains(lines: Iterable[str]) -> Parsed:
    domains: set[str] = set()
    invalid: list[tuple[int, str]] = []
    total = 0
    for n, line in enumerate(lines, 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        total += 1
        entry = line.removeprefix("*.").lstrip(".")
        try:
            name = to_ascii(entry)
        except ValueError:
            invalid.append((n, line))
            continue
        if "." not in name:
            invalid.append((n, line))
            continue
        domains.add(name)
    return Parsed(domains, total, invalid)


@dataclass
class ParsedIPs:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network]
    invalid: list[tuple[int, str]]


def parse_ips(lines: Iterable[str]) -> ParsedIPs:
    """IP addresses and ranges (203.0.113.7, 198.51.100.0/24, 2001:db8::/32), merged."""
    networks = []
    invalid: list[tuple[int, str]] = []
    for n, line in enumerate(lines, 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            networks.append(ipaddress.ip_network(line.strip("[]"), strict=False))
        except ValueError:
            invalid.append((n, line))
    merged = [*ipaddress.collapse_addresses(n for n in networks if n.version == 4),
              *ipaddress.collapse_addresses(n for n in networks if n.version == 6)]
    return ParsedIPs(merged, invalid)


def ip_lines(networks: Iterable[ipaddress.IPv4Network | ipaddress.IPv6Network]) -> list[str]:
    lines = [str(n.network_address) if n.num_addresses == 1 else str(n) for n in networks]
    return lines or [EMPTY_IP]


def remove_overlaps(domains: Iterable[str]) -> list[str]:
    """Drop every domain whose parent is also listed. Returns the rest, sorted."""
    kept: set[str] = set()
    for d in sorted(set(domains), key=lambda d: d.count(".")):
        labels = d.split(".")
        if not any(".".join(labels[i:]) in kept for i in range(1, len(labels))):
            kept.add(d)
    return sorted(kept, key=lambda d: d.split(".")[::-1])


def squid_lines(domains: Iterable[str]) -> list[str]:
    lines = ["." + d for d in remove_overlaps(domains)]
    return lines or [EMPTY]


def read_squid_file(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {line.strip().lstrip(".") for line in path.read_text().splitlines()
            if line.strip() and line.strip() not in (EMPTY, EMPTY_IP)}


def fetch_feed(url: str, dest: Path) -> None:
    if not url.startswith("https://"):
        raise ValueError("the feed URL must use https")
    req = urllib.request.Request(url, headers={"User-Agent": "sentrypi-lists"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
        size = 0
        while chunk := r.read(1 << 16):
            size += len(chunk)
            if size > MAX_FEED_BYTES:
                raise ValueError("feed is too large")
            f.write(chunk)


def check_feed(parsed: Parsed, cfg: ListsConfig) -> str | None:
    """Why a downloaded feed should be rejected, or None if it looks right."""
    if parsed.total < cfg.feed_min_lines:
        return f"only {parsed.total} entries (fewer than {cfg.feed_min_lines})"
    if parsed.total > cfg.feed_max_lines:
        return f"{parsed.total} entries (more than {cfg.feed_max_lines})"
    if len(parsed.invalid) > parsed.total * cfg.feed_max_invalid_fraction:
        return f"{len(parsed.invalid)} lines aren't domain names"
    return None


class Builder:
    def __init__(self, cfg: ListsConfig, fetch: Callable[[str, Path], None] = fetch_feed,
                 run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
        self.cfg = cfg
        self.fetch = fetch
        self.run = run
        self.src = Path(cfg.source_dir)
        self.out = Path(cfg.output_dir)
        self.state = Path(cfg.state_dir)
        self.last_good = self.state / "feed.txt"

    def _own(self, name: str) -> set[str]:
        path = self.src / f"{name}.txt"
        if not path.exists():
            return set()
        parsed = parse_domains(path.read_text(encoding="utf-8").splitlines())
        for n, line in parsed.invalid:
            log.warning("%s line %d isn't a domain name, skipped: %s", path, n, line)
        return parsed.domains

    def _own_ips(self) -> list[str]:
        path = self.src / "allow-ip.txt"
        if not path.exists():
            return ip_lines([])
        parsed = parse_ips(path.read_text(encoding="utf-8").splitlines())
        for n, line in parsed.invalid:
            log.warning("%s line %d isn't an IP address or range, skipped: %s", path, n, line)
        return ip_lines(parsed.networks)

    def _feed(self, download: bool) -> set[str] | None:
        """The feed's domains, or None to keep the current feed.squid as it is."""
        if download:
            self.state.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=self.state, prefix="feed.", suffix=".download")
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                self.fetch(self.cfg.feed_url, tmp)
                parsed = parse_domains(tmp.read_text(encoding="utf-8", errors="replace").splitlines())
                problem = check_feed(parsed, self.cfg)
                if problem is None:
                    tmp.replace(self.last_good)
                    log.info("feed downloaded: %d domains", len(parsed.domains))
                    return parsed.domains
                log.error("feed rejected: %s; keeping the last good copy", problem)
            except Exception as e:
                log.error("feed download failed: %s; keeping the last good copy", e)
            finally:
                tmp.unlink(missing_ok=True)
        if self.last_good.exists():
            return parse_domains(self.last_good.read_text(encoding="utf-8").splitlines()).domains
        log.warning("no good copy of the feed yet; feed.squid stays as it is")
        return None

    def _log_changes(self, name: str, old: set[str], new: set[str]) -> None:
        added, removed = sorted(new - old), sorted(old - new)
        if not (added or removed) or not self.cfg.change_log:
            return
        line = {"time": round(time.time(), 3), "list": name, "added": added, "removed": removed}
        try:
            with open(self.cfg.change_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(line) + "\n")
        except OSError as e:
            log.warning("can't write the change log %s: %s", self.cfg.change_log, e)

    def _squid(self, *args: str) -> bool:
        r = self.run([self.cfg.squid_bin, *args], capture_output=True, text=True)
        if r.returncode != 0:
            log.error("%s %s failed: %s", self.cfg.squid_bin, " ".join(args), (r.stderr or r.stdout).strip())
        return r.returncode == 0

    def build(self, download: bool = True, reload: bool = True) -> int:
        self.out.mkdir(parents=True, exist_ok=True)
        domains: dict[str, set[str] | None] = {
            "allow": self._own("allow"),
            "block": self._own("block"),
            "feed": self._feed(download),
        }
        # file name -> its lines
        files: dict[str, list[str]] = {}
        for name, found in domains.items():
            if found is None and (self.out / f"{name}.squid").exists():
                continue
            files[f"{name}.squid"] = squid_lines(found or set())
        files["allow-ip.squid"] = self._own_ips()
        files["bare-ip.conf"] = BARE_IP_CONF[self.cfg.bare_ip]
        staged: list[str] = []
        for fname, lines in files.items():
            new = self.out / f"{fname}.new"
            new.write_text("\n".join(lines) + "\n", encoding="utf-8")
            new.chmod(0o644)
            staged.append(fname)
            if fname.endswith(".squid"):
                empty = lines in ([EMPTY], [EMPTY_IP])
                log.info("%s: %d entries", fname, 0 if empty else len(lines))
        log.info("visits by bare IP address: %s", "blocked" if self.cfg.bare_ip == "block" else "logged only")

        for name in ("allow", "block", "allow-ip"):
            self._log_changes(name, read_squid_file(self.out / f"{name}.squid"),
                              read_squid_file(self.out / f"{name}.squid.new"))

        # Swap in, keeping the old files until Squid accepts the new ones.
        for fname in staged:
            live, old = self.out / fname, self.out / f"{fname}.old"
            if live.exists():
                shutil.copy2(live, old)
            (self.out / f"{fname}.new").replace(live)

        if not reload:
            return 0
        if not self._squid("-k", "parse"):
            for fname in staged:
                live, old = self.out / fname, self.out / f"{fname}.old"
                if old.exists():
                    old.replace(live)
                else:
                    live.unlink(missing_ok=True)
            log.error("Squid rejected the new lists; the old ones are back in place")
            return 1
        for fname in staged:
            (self.out / f"{fname}.old").unlink(missing_ok=True)
        ok = self.cfg.reload != "restart" and self._squid("-k", "reconfigure")
        if not ok:
            if self.cfg.reload != "restart":
                log.warning("falling back to a full restart of Squid")
            r = self.run(["systemctl", "restart", "squid"], capture_output=True, text=True)
            ok = r.returncode == 0
            if not ok:
                log.error("systemctl restart squid failed: %s", (r.stderr or r.stdout).strip())
        if not ok:
            log.error("Squid didn't reload; it may still be using the old lists")
            return 1
        return 0
