from __future__ import annotations

import threading
import time
from collections import deque


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter.

    Note: Single-process only, appropriate for MeetMind's local modular-monolith
    MVP. Multi-process deployments must move state to a shared store.
    """

    def __init__(self, *, max_attempts: int, window_seconds: int) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check_and_record(self, key: str) -> tuple[bool, int]:
        """Record an attempt and return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._max_attempts:
                retry_after = max(1, int(self._window_seconds - (now - bucket[0])) + 1)
                return False, retry_after

            bucket.append(now)
            # Periodic opportunistic cleanup if bucket count grows large.
            if len(self._buckets) > 4096:
                stale_keys = [k for k, v in self._buckets.items() if not v or v[-1] <= cutoff]
                for stale in stale_keys:
                    self._buckets.pop(stale, None)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
