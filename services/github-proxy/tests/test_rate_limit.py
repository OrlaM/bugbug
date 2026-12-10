import httpx
from conftest import STATIC_TOKEN, Clock
from github_proxy.config import Settings
from github_proxy.rate_limit import RateLimiter


def test_burst_then_refill():
    clock = Clock(0.0)
    limiter = RateLimiter(per_minute=60, burst=3, clock=clock)
    assert [limiter.check("a") for _ in range(3)] == [None, None, None]
    assert limiter.check("a") == 1.0
    clock.now += 1
    assert limiter.check("a") is None
    assert limiter.check("a") is not None


def test_callers_are_counted_separately():
    limiter = RateLimiter(per_minute=60, burst=1, clock=Clock(0.0))
    assert limiter.check("a") is None
    assert limiter.check("a") is not None
    assert limiter.check("b") is None


def test_idle_callers_are_pruned():
    clock = Clock(0.0)
    limiter = RateLimiter(per_minute=60, burst=2, clock=clock, max_callers=2)
    limiter.check("a")
    limiter.check("b")
    clock.now += 10
    limiter.check("c")
    assert set(limiter._buckets) == {"c"}


def test_proxy_returns_429_with_retry_after(make_client, github):
    github.route("GET", "api.github.com", "/repos/o/r", httpx.Response(200, json={}))
    client = make_client(
        Settings(
            static_token=STATIC_TOKEN, rate_limit_per_minute=30, rate_limit_burst=2
        )
    )
    assert client.get("/api/v3/repos/o/r").status_code == 200
    assert client.get("/api/v3/repos/o/r").status_code == 200
    response = client.get("/api/v3/repos/o/r")
    assert response.status_code == 429
    assert response.headers["retry-after"] == "2"
    assert len(github.upstream()) == 2
    # Another caller isn't affected, and health checks aren't limited.
    other = {"X-Forwarded-For": "10.0.0.9"}
    assert client.get("/api/v3/repos/o/r", headers=other).status_code == 200
    assert client.get("/health").status_code == 200
