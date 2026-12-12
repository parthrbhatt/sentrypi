"""Turn whatever a front end sends into a clean host name.

Lowercase, strip the port and trailing dot, convert to punycode, and work out the
registrable domain (eTLD+1) from the bundled public suffix list.
"""

import ipaddress
import re
from dataclasses import dataclass
from functools import cache

import idna
from publicsuffixlist import PublicSuffixList

# DNS labels in practice: letters, digits, hyphens and (in real host names) underscores.
_LABEL = re.compile(r"^(?!-)[a-z0-9_-]{1,63}(?<!-)$")


@dataclass(frozen=True, slots=True)
class Host:
    name: str
    registrable: str
    tld: str
    is_ip: bool = False


@cache
def _psl() -> PublicSuffixList:
    return PublicSuffixList()


def _strip_port(raw: str) -> str:
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            raise ValueError("unclosed IPv6 bracket")
        return raw[1:end]
    if raw.count(":") == 1:
        host, _, port = raw.partition(":")
        if port and not port.isdigit():
            raise ValueError("bad port")
        return host
    return raw


def to_ascii(name: str) -> str:
    """Lowercase and punycode a host name, or raise ValueError."""
    name = name.strip().lower().rstrip(".")
    if not name or len(name) > 253:
        raise ValueError("empty or too long")
    if not name.isascii():
        try:
            name = idna.encode(name, uts46=True).decode("ascii")
        except idna.IDNAError as e:
            raise ValueError(f"bad international name: {e}") from e
    labels = name.split(".")
    if not all(_LABEL.match(label) for label in labels):
        raise ValueError("bad label")
    return name


def normalise(raw: str) -> Host:
    """Clean a host name. Raises ValueError for anything that isn't a host."""
    raw = raw.strip()
    if not raw or raw == "-":
        raise ValueError("empty")
    host = _strip_port(raw).lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return Host(name=ip.compressed, registrable=ip.compressed, tld="", is_ip=True)
    name = to_ascii(host)
    if "." not in name:
        raise ValueError("no dot in host name")
    psl = _psl()
    registrable = psl.privatesuffix(name) or name
    tld = psl.publicsuffix(name) or name.rsplit(".", 1)[-1]
    return Host(name=name, registrable=registrable, tld=tld)
