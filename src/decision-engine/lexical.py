"""Lexical signals about a host name: numbers a model can't reliably count or compute itself.

"Domain" means the label the owner registered: paypa1-account in login.paypa1-account.co.uk.
Punycode labels are measured in their Unicode form, so xn-- adds no digits or hyphens.
"""

import math
from collections import Counter
from typing import Any

from sentrypi_common.normalise import Host


def entropy(text: str) -> float:
    """Shannon entropy in bits per character, rounded to 2 places."""
    if not text:
        return 0.0
    n = len(text)
    return round(sum(c / n * math.log2(n / c) for c in Counter(text).values()), 2)


def _unicode(label: str) -> str:
    if label.startswith("xn--"):
        try:
            return label[4:].encode("ascii").decode("punycode")
        except UnicodeError:
            pass
    return label


def _owned_labels(host: Host) -> list[str]:
    suffix = "." + host.tld
    if host.name.endswith(suffix) and len(host.name) > len(suffix):
        labels = host.name[: -len(suffix)].split(".")
    else:
        labels = host.name.split(".")[:1]
    return [_unicode(label) for label in labels]


def features(host: Host) -> dict[str, Any]:
    labels = _owned_labels(host)
    domain = labels[-1]
    return {
        "punycode": any(label.startswith("xn--") for label in host.name.split(".")),
        "subdomain_depth": len(labels) - 1,
        "host_length": len(host.name),
        "domain_entropy": entropy(domain),
        "max_label_entropy": max(entropy(label) for label in labels),
        "domain_digit_ratio": round(sum(c.isdigit() for c in domain) / max(len(domain), 1), 2),
        "domain_hyphens": domain.count("-"),
    }
