from llm_gateway.limits import Cache, Ledger, RateLimiter


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_rate_limiter_allows_burst_then_refills():
    clock = Clock()
    limiter = RateLimiter(clock)
    assert [limiter.wait_seconds("a", 2) for _ in range(3)] == [0, 0, 30]
    assert limiter.wait_seconds("b", 2) == 0
    clock.now = 30
    assert limiter.wait_seconds("a", 2) == 0
    assert limiter.wait_seconds("a", 2) == 30


def test_cache_expires_and_evicts_least_recent():
    clock = Clock()
    cache = Cache(seconds=10, entries=2, clock=clock)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1
    cache.put("c", 3)
    assert (cache.get("a"), cache.get("b"), cache.get("c")) == (1, None, 3)
    clock.now = 10
    assert cache.get("a") is None


def test_ledger_reservations_and_days(tmp_path):
    day = ["2026-01-01"]
    ledger = Ledger(tmp_path / "usage.db", today=lambda: day[0])
    assert ledger.reserve("a", 60, budget=100)
    assert not ledger.reserve("a", 60, budget=100)
    assert ledger.reserve("b", 60, budget=100)
    ledger.record("a", "m", 1, 2, 30)
    ledger.release("a", 60)
    assert ledger.reserve("a", 70, budget=100)
    assert Ledger(tmp_path / "usage.db", today=lambda: day[0]).spent("a") == 30
    day[0] = "2026-01-02"
    assert ledger.spent("a") == 0
