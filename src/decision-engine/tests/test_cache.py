from sentrypi_decision_engine.cache import DecisionCache
from sentrypi_decision_engine.decision import Decision, failopen


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def dec(host, verdict="allow", ttl=60):
    return Decision(host, verdict, "jev", "r", f"jev:{verdict}:0.90", ttl, "default")


def test_get_put_and_expiry():
    clock = Clock()
    c = DecisionCache(clock=clock)
    c.put("a.com", dec("a.com", ttl=60))
    assert c.get("a.com").domain == "a.com"
    clock.now += 61
    assert c.get("a.com") is None
    assert len(c) == 0


def test_lru_eviction_keeps_recent():
    c = DecisionCache(max_entries=2, clock=Clock())
    c.put("a.com", dec("a.com"))
    c.put("b.com", dec("b.com"))
    c.get("a.com")
    c.put("c.com", dec("c.com"))
    assert c.get("b.com") is None
    assert c.get("a.com") and c.get("c.com")


def test_failopen_never_replaces_a_real_answer():
    c = DecisionCache(clock=Clock())
    c.put("a.com", dec("a.com", "block"))
    c.put_failopen("a.com", failopen("a.com", "timeout"))
    assert c.get("a.com").verdict == "block"
    c.put_failopen("b.com", failopen("b.com", "timeout"))
    assert c.get("b.com").is_failopen


def test_forget_drops_subdomains():
    c = DecisionCache(clock=Clock())
    for h in ("example.com", "cdn.example.com", "notexample.com"):
        c.put(h, dec(h))
    assert c.forget("example.com") == 2
    assert c.get("notexample.com") is not None


def test_save_and_load_round_trip_skips_failopen_and_expired(tmp_path):
    clock = Clock()
    c = DecisionCache(clock=clock)
    c.put("keep.com", dec("keep.com", "block", ttl=600))
    c.put("short.com", dec("short.com", ttl=10))
    c.put("fo.com", failopen("fo.com", "timeout"))
    path = tmp_path / "cache.sqlite"
    assert c.save(path) == 3 - 1
    clock.now += 20
    fresh = DecisionCache(clock=clock)
    assert fresh.load(path) == 1
    assert fresh.get("keep.com").verdict == "block"
    assert fresh.get("short.com") is None and fresh.get("fo.com") is None


def test_load_missing_file_is_empty(tmp_path):
    assert DecisionCache().load(tmp_path / "none.sqlite") == 0
