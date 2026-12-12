"""A stand-in for the websites behind Squid in the end-to-end test.

Answers every GET with 200 and "sentrypi-e2e-origin <Host header>", in plain HTTP on each
port it is given. Squid's test hosts file points every test domain here, so allowed
requests get a real answer without touching the internet. Port 443 speaks plain HTTP
too: the tests open a CONNECT tunnel to it with curl --proxytunnel and an http:// URL.

    python e2e/origin.py --address 198.18.0.10 --port 80 --port 443
"""

import argparse
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        body = f"sentrypi-e2e-origin {self.headers.get('Host', '')}\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        print(f"origin: {self.address_string()} {format % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--address", default="198.18.0.10")
    parser.add_argument("--port", type=int, action="append", required=True)
    args = parser.parse_args()
    servers = [ThreadingHTTPServer((args.address, p), Handler) for p in args.port]
    for s in servers:
        s.daemon_threads = True
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print(f"origin: listening on {args.address} ports {args.port}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
