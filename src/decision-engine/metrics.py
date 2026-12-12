"""Counters for /metrics, in Prometheus text format."""

from collections import Counter


class Metrics:
    def __init__(self) -> None:
        self.decisions: Counter[tuple[str, str, str]] = Counter()
        self.failopen: Counter[str] = Counter()
        self.jev_calls: Counter[str] = Counter()
        self.jev_latency_sum = 0.0
        self.jev_latency_count = 0
        self.cache_hits = 0
        self.cache_misses = 0

    def decided(self, source: str, verdict: str, cached: bool, tag: str) -> None:
        self.decisions[(source, verdict, "true" if cached else "false")] += 1
        if source == "failopen" and not cached:
            self.failopen[tag.removeprefix("failopen:")] += 1

    def jev(self, ok: bool, latency: float | None = None) -> None:
        self.jev_calls["ok" if ok else "error"] += 1
        if latency is not None:
            self.jev_latency_sum += latency
            self.jev_latency_count += 1

    def render(self, cache_entries: int, breaker_open: bool) -> str:
        out = [
            "# HELP sentrypi_decisions_total Decisions returned, by source and verdict.",
            "# TYPE sentrypi_decisions_total counter",
        ]
        for (source, verdict, cached), n in sorted(self.decisions.items()):
            out.append(f'sentrypi_decisions_total{{source="{source}",verdict="{verdict}",cached="{cached}"}} {n}')
        out += ["# HELP sentrypi_failopen_total Fail-open answers, by reason.", "# TYPE sentrypi_failopen_total counter"]
        for reason, n in sorted(self.failopen.items()):
            out.append(f'sentrypi_failopen_total{{reason="{reason}"}} {n}')
        out += ["# TYPE sentrypi_cache_hits_total counter", f"sentrypi_cache_hits_total {self.cache_hits}"]
        out += ["# TYPE sentrypi_cache_misses_total counter", f"sentrypi_cache_misses_total {self.cache_misses}"]
        out += ["# TYPE sentrypi_jev_calls_total counter"]
        for outcome, n in sorted(self.jev_calls.items()):
            out.append(f'sentrypi_jev_calls_total{{outcome="{outcome}"}} {n}')
        out += [
            "# TYPE sentrypi_jev_latency_seconds summary",
            f"sentrypi_jev_latency_seconds_sum {self.jev_latency_sum:.6f}",
            f"sentrypi_jev_latency_seconds_count {self.jev_latency_count}",
            "# TYPE sentrypi_cache_entries gauge",
            f"sentrypi_cache_entries {cache_entries}",
            "# TYPE sentrypi_breaker_open gauge",
            f"sentrypi_breaker_open {int(breaker_open)}",
        ]
        return "\n".join(out) + "\n"
