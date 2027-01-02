from __future__ import annotations

import threading
import time
from collections import deque


class SlidingWindowRateLimiter:
    """Thread-safe, bounded-memory in-memory sliding-window rate limiter.

    Note: Single-process only, appropriate for MeetMind's local modular-monolith
    MVP. Multi-process or multi-host deployments must move state to a shared store.
    """

    def __init__(
        self,
        *,
        max_attempts: int,
        window_seconds: int,
        max_keys: int = 4096,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1.")
        if window_seconds < 1:
            raise ValueError("window_seconds must be at least 1.")
        if max_keys < 1:
            raise ValueError("max_keys must be at least 1.")
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._max_keys = max_keys
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    @property
    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def _prune_expired_locked(self, cutoff: float) -> None:
        stale_keys = [k for k, v in self._buckets.items() if not v or v[-1] <= cutoff]
        for stale in stale_keys:
            self._buckets.pop(stale, None)

    def _earliest_retry_after_locked(self, now: float) -> int:
        earliest_ts = min(
            (v[0] for v in self._buckets.values() if v),
            default=now,
        )
        return max(1, int(self._window_seconds - (now - earliest_ts)) + 1)

    def check_and_record(self, key: str) -> tuple[bool, int]:
        """Record an attempt and return (allowed, retry_after_seconds).

        Never evicts an active (unexpired) bucket. When ``max_keys`` is reached
        after pruning expired buckets, new unseen keys fail closed without
        clearing or weakening any existing key's rate-limit history.
        """
        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._prune_expired_locked(cutoff)
                if len(self._buckets) >= self._max_keys:
                    return False, self._earliest_retry_after_locked(now)
                bucket = deque()
                self._buckets[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._max_attempts:
                retry_after = max(1, int(self._window_seconds - (now - bucket[0])) + 1)
                return False, retry_after

            bucket.append(now)
            # Periodic opportunistic cleanup if bucket count grows large.
            if len(self._buckets) > self._max_keys // 2:
                self._prune_expired_locked(cutoff)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
