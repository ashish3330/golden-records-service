"""In-process token-bucket rate limiter.

Each client (API key if sent, else client IP) gets its own bucket per tenant:
`rate` tokens refill per second up to `burst`. A request spends one token; with
none left it gets 429 plus Retry-After. The defaults (10 req/s, burst 20) mirror
the upstream Northstar contract in metadata.json.

Single-process only: with several replicas, move the buckets to Redis
(see ARCHITECTURE.md).
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Callable


@dataclass
class Decision:
    allowed: bool
    limit: int
    remaining: int
    retry_after: float  # seconds until one token is available (0 if allowed)


class TokenBucketLimiter:
    def __init__(self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic, max_keys: int = 10_000):
        if rate <= 0 or burst < 1:
            raise ValueError("rate must be > 0 and burst >= 1")
        self.rate, self.burst, self.clock, self.max_keys = rate, burst, clock, max_keys
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last_refill)
        self._lock = threading.Lock()

    def check(self, key: str, cost: float = 1.0) -> Decision:
        now = self.clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.burst), now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens >= cost:
                tokens -= cost
                allowed, retry = True, 0.0
            else:
                allowed, retry = False, (cost - tokens) / self.rate
            self._buckets[key] = (tokens, now)
            if len(self._buckets) > self.max_keys:
                self._evict(now)
        return Decision(allowed, self.burst, int(tokens), retry)

    def _evict(self, now: float) -> None:
        # Buckets idle long enough to be full again carry no state; drop them.
        full_after = self.burst / self.rate
        for k in [k for k, (_, last) in self._buckets.items() if now - last >= full_after]:
            del self._buckets[k]

    @staticmethod
    def retry_after_header(d: Decision) -> str:
        return str(max(1, math.ceil(d.retry_after)))
