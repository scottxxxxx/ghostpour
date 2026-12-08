from app.services.rate_limiter import RateLimiter


def test_allows_within_limit():
    limiter = RateLimiter()
    for _ in range(5):
        allowed, _ = limiter.check("user1", rpm_limit=5)
        assert allowed


def test_blocks_at_limit():
    limiter = RateLimiter()
    for _ in range(5):
        limiter.check("user1", rpm_limit=5)
    allowed, retry_after = limiter.check("user1", rpm_limit=5)
    assert not allowed
    assert retry_after > 0


def test_separate_users():
    limiter = RateLimiter()
    for _ in range(5):
        limiter.check("user1", rpm_limit=5)
    # user2 should still be allowed
    allowed, _ = limiter.check("user2", rpm_limit=5)
    assert allowed


def test_unlimited_rate():
    limiter = RateLimiter()
    for _ in range(100):
        allowed, _ = limiter.check("user1", rpm_limit=1000)
        assert allowed


# --- eviction (2026-12-08) ---------------------------------------------------

class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _clocked(monkeypatch):
    from app.services import rate_limiter as rl
    clock = _Clock()
    monkeypatch.setattr(rl.time, "monotonic", clock)
    return RateLimiter(), clock


def test_keys_whose_window_emptied_are_swept(monkeypatch):
    """Every distinct IP used to leave a key behind forever."""
    limiter, clock = _clocked(monkeypatch)
    for i in range(1000):
        limiter.check(f"ping:{i}", rpm_limit=5)
    assert len(limiter._buckets) == 1000
    clock.t += 61                                   # every window has emptied
    limiter.check("ping:new", rpm_limit=5)          # the sweep rides a check
    assert set(limiter._buckets) == {"ping:new"}


def test_a_key_still_inside_its_window_is_kept_and_still_limited(monkeypatch):
    limiter, clock = _clocked(monkeypatch)
    for _ in range(5):
        limiter.check("busy", rpm_limit=5)
    clock.t += 59.5
    limiter._last_sweep = clock.t - 61              # force a sweep on the next check
    allowed, _ = limiter.check("busy", rpm_limit=5)
    assert not allowed, "sweeping must never reset a live window"


def test_an_hourly_key_survives_a_sweep_inside_its_hour(monkeypatch):
    """Crash intake counts per hour; a one-minute sweep must not forget it."""
    limiter, clock = _clocked(monkeypatch)
    for _ in range(3):
        limiter.check("crash:dev1", rpm_limit=3, window=3600.0)
    clock.t += 120
    limiter.check("other", rpm_limit=5)             # sweeps
    assert "crash:dev1" in limiter._buckets
    allowed, _ = limiter.check("crash:dev1", rpm_limit=3, window=3600.0)
    assert not allowed


def test_the_sweep_is_rate_limited_itself(monkeypatch):
    limiter, clock = _clocked(monkeypatch)
    calls = []
    real = limiter._sweep
    monkeypatch.setattr(limiter, "_sweep", lambda now: calls.append(now) or real(now))
    clock.t += 61
    for _ in range(100):
        limiter.check("k", rpm_limit=1000)
    assert len(calls) == 1
