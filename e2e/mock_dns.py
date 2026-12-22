"""A mock DNS server for the end-to-end test: answers from a tiny fixed zone, never forwards.

The decision engine reaches it through a private /etc/resolv.conf (see e2e/run.sh), so its
DNS lookups for the facts it sends Jev stay on this machine. The addresses are public ones
because the engine keeps only public addresses; nothing ever connects to them.

    records.e2e.test   A and AAAA, each with a private address the engine must drop
    alias.e2e.test     CNAME to edge.e2e.test, which has an A record
    e2e.test           NS ns1.e2e.test and ns2.e2e.test
    dnsdrop.e2e.test   never answered, so the engine's lookups time out
    anything else      NXDOMAIN

    python e2e/mock_dns.py --listen 127.53.0.1:53
"""

import argparse
import socket

import dns.exception
import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype
import dns.rrset

ZONE: dict[tuple[str, str], list[str]] = {
    ("records.e2e.test.", "A"): ["11.22.33.45", "11.22.33.44", "10.0.0.7"],
    ("records.e2e.test.", "AAAA"): ["2a01:4f8::1", "fd00::7"],
    ("alias.e2e.test.", "CNAME"): ["edge.e2e.test."],
    ("edge.e2e.test.", "A"): ["11.22.33.46"],
    ("e2e.test.", "NS"): ["ns2.e2e.test.", "ns1.e2e.test."],
}
NAMES = {name for name, _ in ZONE}
DROP = {"dnsdrop.e2e.test."}


def respond(query: dns.message.Message) -> dns.message.Message | None:
    question = query.question[0]
    name = question.name.to_text().lower()
    rdtype = dns.rdatatype.to_text(question.rdtype)
    if name in DROP:
        return None
    response = dns.message.make_response(query)
    response.flags |= dns.flags.AA
    if name not in NAMES:
        response.set_rcode(dns.rcode.NXDOMAIN)
        return response
    while (name, "CNAME") in ZONE and rdtype != "CNAME":
        target = ZONE[(name, "CNAME")][0]
        response.answer.append(dns.rrset.from_text(name, 60, "IN", "CNAME", target))
        name = target
    if values := ZONE.get((name, rdtype)):
        response.answer.append(dns.rrset.from_text(name, 60, "IN", rdtype, *values))
    return response


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen", default="127.53.0.1:53", help="host:port to listen on (UDP)")
    args = parser.parse_args()
    host, _, port = args.listen.rpartition(":")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((host, int(port)))
    print(f"mock-dns: listening on {args.listen}", flush=True)
    while True:
        wire, client = sock.recvfrom(4096)
        try:
            query = dns.message.from_wire(wire)
        except dns.exception.DNSException:
            continue
        response = respond(query)
        q = query.question[0]
        print(f"mock-dns: {q.name} {dns.rdatatype.to_text(q.rdtype)} "
              f"{dns.rcode.to_text(response.rcode()) if response else 'dropped'}", flush=True)
        if response is not None:
            sock.sendto(response.to_wire(), client)


if __name__ == "__main__":
    main()
