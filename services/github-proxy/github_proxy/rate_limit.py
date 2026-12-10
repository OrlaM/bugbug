"""Per-caller rate limiting: a token bucket per caller address.

In memory, so each instance counts separately: with N instances a caller can
make up to N times the limit. That's acceptable while the limit only stops one
caller spending the shared GitHub token's quota; a shared store (e.g. Redis)
would be needed to make it exact.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    def __init__(
        self,
        per_minute: int,
        burst: int,
        clock: Callable[[], float] = time.monotonic,
        max_callers: int = 10_000,
    ) -> None:
        self._rate = per_minute / 60
        self._burst = float(burst)
        self._clock = clock
        self._max_callers = max_callers
        self._buckets: dict[str, _Bucket] = {}

    def check(self, caller: str) -> float | None:
        """Take one request for ``caller``: None if allowed, else seconds to wait."""
        now = self._clock()
        bucket = self._buckets.get(caller)
        if bucket is None:
            if len(self._buckets) >= self._max_callers:
                self._prune(now)
            bucket = self._buckets[caller] = _Bucket(self._burst, now)
        else:
            bucket.tokens = min(
                self._burst, bucket.tokens + (now - bucket.updated) * self._rate
            )
            bucket.updated = now
        if bucket.tokens >= 1:
            bucket.tokens -= 1
            return None
        return (1 - bucket.tokens) / self._rate

    def _prune(self, now: float) -> None:
        # A bucket that would have refilled completely is the same as no bucket.
        full_after = self._burst / self._rate
        self._buckets = {
            caller: bucket
            for caller, bucket in self._buckets.items()
            if now - bucket.updated < full_after
        }
