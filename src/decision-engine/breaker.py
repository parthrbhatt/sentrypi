"""Circuit breaker: after N Jev failures in a row, skip Jev for a while and fail open at once."""

import time
from collections.abc import Callable


class Breaker:
    def __init__(self, failures: int = 5, cooldown: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold = failures
        self.cooldown = cooldown
        self._clock = clock
        self._failures = 0
        self._open_until = 0.0

    def is_open(self) -> bool:
        return self._clock() < self._open_until

    def ok(self) -> None:
        self._failures = 0
        self._open_until = 0.0

    def fail(self) -> None:
        self._failures += 1
        # Still at or past the threshold after the cooldown: one more failure reopens it.
        if self._failures >= self.threshold:
            self._open_until = self._clock() + self.cooldown
