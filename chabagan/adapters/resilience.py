"""Circuit breaker for outbound adapters (Section 19): an LLM outage opens the breaker and the
caller falls back to rules without waiting on the dead dependency again."""
from __future__ import annotations

import threading
import time


class CircuitOpen(Exception):
    pass


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 2, reset_seconds: float = 60):
        self.name, self.threshold, self.reset_seconds = name, failure_threshold, reset_seconds
        self.failures, self.opened_at, self.last_error = 0, None, None
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if time.monotonic() - self.opened_at >= self.reset_seconds else "open"

    def before(self) -> None:
        if self.state == "open":
            raise CircuitOpen(f"{self.name} circuit open after {self.failures} failures (last: {self.last_error})")

    def success(self) -> None:
        with self._lock:
            self.failures, self.opened_at = 0, None

    def failure(self, err: str) -> None:
        with self._lock:
            self.failures += 1
            self.last_error = err
            if self.failures >= self.threshold:
                self.opened_at = time.monotonic()

    def status(self) -> dict:
        return {"name": self.name, "state": self.state, "failures": self.failures, "last_error": self.last_error}
