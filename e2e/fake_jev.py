"""A fake Jev for the end-to-end test: answers TypeSafe's POST /v1/systemone like OpenRouter.

The decision engine reaches it through an ordinary [jev.<provider>] table whose base_url
points here, so no real Jev call is made and no API key is needed. The answer depends on
the first label of the host in the request's state, without trailing digits (error1 is error):

    ads.*      advertising          -> the engine blocks it (category rule)
    malware.*  very likely malware  -> blocks it (risk rule)
    cdn.*      infrastructure       -> allows it
    slow.*     like ads.*, but after 1.5 s: past the 0.8 s budget, inside the 3 s timeout
    hang.*     never answers in time (10 s)
    error.*    HTTP 500
    myallow.*  like ads.*, to prove the allow list beats Jev
    anything else: an ordinary site, allowed

GET /calls returns how many times each host was asked about, so tests can check that
lists never reach Jev and that the cache stops a second call. With --record, every request
body is also appended to a file as one JSON line, so tests can check exactly what Jev was sent.

    python e2e/fake_jev.py --listen 127.0.0.1:18081 --record requests.jsonl
"""

import argparse
import json
import re
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CATEGORIES = ("general", "infrastructure", "ads_tracking", "malware_phishing", "adult", "gambling")


def answer(category: dict[str, float], risk: list[float], block: float) -> dict:
    probs = {c: category.get(c, 0.0) for c in CATEGORIES}
    return {
        "model": "fake/jev-e2e",
        "usage": {"input_tokens": 100, "output_tokens": 3, "cost": 0.0},
        "answers": {
            "category": {"type": "choice", "choice": max(probs, key=probs.get), "confidence": max(probs.values()),
                         "probabilities": probs},
            "risk": {"type": "score", "score": 0.0, "confidence": max(risk),
                     "legend": {str(i): str(i) for i in range(4)},
                     "probabilities": {str(i): p for i, p in enumerate(risk)}},
            "block": {"type": "noul", "noul": block},
        },
    }


ADS = answer({"ads_tracking": 0.95, "general": 0.05}, [0.3, 0.5, 0.15, 0.05], 0.93)
MALWARE = answer({"malware_phishing": 0.6, "general": 0.4}, [0.02, 0.03, 0.05, 0.9], 0.97)
INFRA = answer({"infrastructure": 0.9, "general": 0.1}, [0.9, 0.08, 0.01, 0.01], 0.02)
GENERAL = answer({"general": 0.9, "infrastructure": 0.1}, [0.8, 0.17, 0.02, 0.01], 0.05)

# first label -> (seconds to wait, HTTP status, answer)
RULES: dict[str, tuple[float, int, dict]] = {
    "ads": (0, 200, ADS),
    "malware": (0, 200, MALWARE),
    "cdn": (0, 200, INFRA),
    "slow": (1.5, 200, ADS),
    "hang": (10, 200, GENERAL),
    "error": (0, 500, {"error": {"message": "fake failure"}}),
    "myallow": (0, 200, ADS),
}

calls: Counter[str] = Counter()
lock = threading.Lock()
record_path = ""


def read_body(handler: BaseHTTPRequestHandler) -> dict:
    raw = handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
    if handler.headers.get("Content-Encoding") == "zstd":
        from compression import zstd

        raw = zstd.decompress(raw)
    return json.loads(raw)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_json(self, status: int, data: object) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/calls":
            with lock:
                self.send_json(200, dict(calls))
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/v1/systemone":
            self.send_json(404, {"error": "not found"})
            return
        body = read_body(self)
        host = str(body.get("state", {}).get("host", ""))
        with lock:
            calls[host] += 1
            if record_path:
                with open(record_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(body) + "\n")
        label = re.sub(r"\d+$", "", host.split(".")[0])
        delay, status, data = RULES.get(label, (0, 200, GENERAL))
        if delay:
            time.sleep(delay)
        try:
            self.send_json(status, data)
        except (BrokenPipeError, ConnectionResetError):
            # The engine gave up waiting, as it should for hang.*.
            pass

    def log_message(self, format: str, *args: object) -> None:
        print(f"fake-jev: {self.address_string()} {format % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen", default="127.0.0.1:18081", help="host:port to listen on")
    parser.add_argument("--record", default="", help="append every request body to this file, one JSON line each")
    args = parser.parse_args()
    global record_path
    record_path = args.record
    host, _, port = args.listen.rpartition(":")
    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.daemon_threads = True
    print(f"fake-jev: listening on {args.listen}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
