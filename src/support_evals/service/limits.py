"""Per-client rate limit (token bucket) for the endpoints that spend model tokens.

A client is the signed-in user, or the IP address for guests (a guest can create many conversations, so the
conversation id is not a useful key). In-process: with several instances, move the buckets to the shared database
or the edge (see docs/ROLLOUT.md). The per-client daily spend cap lives in the engine, where the cost is known.
"""

from __future__ import annotations

import threading
import time


class RateLimiter:
    def __init__(self, per_min: float, burst: int, clock=time.monotonic):
        self.rate = per_min / 60.0
        self.burst = float(burst)
        self.clock = clock
        self._b: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def take(self, key: str) -> float:
        """Spend one token. Returns 0 when allowed, else the seconds until a token is available."""
        with self._lock:
            now = self.clock()
            tokens, last = self._b.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens >= 1:
                self._b[key] = (tokens - 1, now)
                return 0.0
            self._b[key] = (tokens, now)
            return (1 - tokens) / self.rate
