"""In-memory LRU of decisions, keyed by full host name, with per-entry TTLs.

Saved to a small SQLite file every few minutes and at shutdown, so a restart doesn't
ask Jev about every domain again. Fail-open answers are never saved.
"""

import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from sentrypi_decision_engine.decision import Decision

_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    host TEXT PRIMARY KEY,
    expires REAL NOT NULL,
    verdict TEXT NOT NULL,
    source TEXT NOT NULL,
    reason TEXT NOT NULL,
    tag TEXT NOT NULL,
    ttl INTEGER NOT NULL,
    rule TEXT NOT NULL
)
"""


class DecisionCache:
    def __init__(self, max_entries: int = 50_000, clock: Callable[[], float] = time.time) -> None:
        self.max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, Decision]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, host: str) -> Decision | None:
        item = self._entries.get(host)
        if item is None:
            return None
        expires, decision = item
        if expires <= self._clock():
            del self._entries[host]
            return None
        self._entries.move_to_end(host)
        return decision

    def put(self, host: str, decision: Decision) -> None:
        self._entries[host] = (self._clock() + decision.ttl_seconds, decision)
        self._entries.move_to_end(host)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def put_failopen(self, host: str, decision: Decision) -> None:
        """Store a fail-open answer unless a real answer is already cached."""
        current = self.get(host)
        if current is None or current.is_failopen:
            self.put(host, decision)

    def forget(self, domain: str) -> int:
        """Drop a domain and all its subdomains. Returns how many entries went."""
        suffix = "." + domain
        gone = [h for h in self._entries if h == domain or h.endswith(suffix)]
        for h in gone:
            del self._entries[h]
        return len(gone)

    def save(self, path: str | Path) -> int:
        """Write unexpired, non-fail-open entries to SQLite atomically. Returns the count."""
        now = self._clock()
        rows = [
            (h, exp, d.verdict, d.source, d.reason, d.tag, d.ttl_seconds, d.rule)
            for h, (exp, d) in self._entries.items()
            if exp > now and not d.is_failopen
        ]
        path = Path(path)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.unlink(missing_ok=True)
        with sqlite3.connect(tmp) as db:
            db.execute(_SCHEMA)
            db.executemany("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?)", rows)
        db.close()
        tmp.replace(path)
        return len(rows)

    def load(self, path: str | Path) -> int:
        """Read entries saved by save(), skipping expired ones. Returns the count."""
        path = Path(path)
        if not path.exists():
            return 0
        now = self._clock()
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = db.execute(
                "SELECT host, expires, verdict, source, reason, tag, ttl, rule "
                "FROM decisions WHERE expires > ? ORDER BY expires",
                (now,),
            ).fetchall()
        finally:
            db.close()
        for host, exp, verdict, source, reason, tag, ttl, rule in rows:
            self._entries[host] = (exp, Decision(host, verdict, source, reason, tag, ttl, rule))
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        return len(rows)
