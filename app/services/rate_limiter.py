import time
from collections import defaultdict


# How often (seconds) check() sweeps out keys whose window has emptied.
_SWEEP_EVERY_SECONDS = 60.0


class RateLimiter:
    """In-memory sliding window rate limiter. Resets on process restart.

    Keys whose window has emptied are swept out (2026-12-08). Before, every
    key ever checked stayed in `_buckets` for the life of the process, an
    empty list per key, and several limiters are keyed per IP or per device
    on unauthenticated routes (telemetry pings, companion downloads,
    unsubscribe, acquisition, sign-in), so the map grew with every distinct
    address that ever called. The sweep runs inside check() at most once a
    minute and drops a key only when no timestamp is left inside the window
    it was last checked with, which is exactly when check() would treat it
    as new anyway, so no answer changes.
    """

    def __init__(self):
        self._buckets: dict[str, list[float]] = defaultdict(list)
        self._windows: dict[str, float] = {}
        self._last_sweep = time.monotonic()

    def _sweep(self, now: float) -> int:
        """Drop keys with nothing left in their window. Returns how many."""
        dead = [k for k, ts in self._buckets.items()
                if not ts or now - ts[-1] >= self._windows.get(k, 60.0)]
        for k in dead:
            self._buckets.pop(k, None)
            self._windows.pop(k, None)
        self._last_sweep = now
        return len(dead)

    def check(self, user_id: str, rpm_limit: int, window: float = 60.0) -> tuple[bool, int]:
        """Check if request is allowed.

        `rpm_limit` is the number of requests allowed per `window` seconds;
        the window defaults to a minute, which every caller but one uses.
        Crash intake (app/routers/diagnostics.py) counts per hour. A key
        must always be checked with the same window, so callers give each
        window its own key prefix.

        Returns (allowed, retry_after_seconds).
        """
        now = time.monotonic()
        if now - self._last_sweep >= _SWEEP_EVERY_SECONDS:
            self._sweep(now)
        self._windows[user_id] = window

        bucket = self._buckets[user_id]
        self._buckets[user_id] = [t for t in bucket if now - t < window]
        bucket = self._buckets[user_id]

        if len(bucket) >= rpm_limit:
            oldest = bucket[0]
            retry_after = int(window - (now - oldest)) + 1
            return False, retry_after

        bucket.append(now)
        return True, 0

    def peek(self, user_id: str, rpm_limit: int, window: float = 60.0) -> tuple[bool, int]:
        """What `check` would answer, without taking a slot.

        For a caller holding several limits at once (Help Ask: per device
        per hour, per device per day, per IP per hour): it peeks at all of
        them and only then takes a slot in each, so a request one limit
        refuses is not counted against the others.
        """
        now = time.monotonic()
        live = [t for t in self._buckets.get(user_id, ()) if now - t < window]
        if len(live) >= rpm_limit:
            return False, (int(window - (now - live[0])) + 1) if live else int(window)
        return True, 0
