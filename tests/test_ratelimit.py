import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.ratelimit import TokenBucketLimiter
from conftest import DATA


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_burst_then_reject_then_refill():
    clock = FakeClock()
    rl = TokenBucketLimiter(rate=2, burst=3, clock=clock)
    assert [rl.check("a").allowed for _ in range(4)] == [True, True, True, False]
    d = rl.check("a")
    assert not d.allowed and d.retry_after == pytest.approx(0.5)
    clock.t += 0.5
    assert rl.check("a").allowed
    assert not rl.check("a").allowed


def test_refill_caps_at_burst():
    clock = FakeClock()
    rl = TokenBucketLimiter(rate=10, burst=2, clock=clock)
    clock.t += 3600
    assert [rl.check("a").allowed for _ in range(3)] == [True, True, False]


def test_keys_are_independent():
    clock = FakeClock()
    rl = TokenBucketLimiter(rate=1, burst=1, clock=clock)
    assert rl.check("a").allowed and not rl.check("a").allowed
    assert rl.check("b").allowed


def test_idle_buckets_are_evicted():
    clock = FakeClock()
    rl = TokenBucketLimiter(rate=1, burst=1, clock=clock, max_keys=2)
    for k in "abc":
        rl.check(k)
        clock.t += 5
    assert len(rl._buckets) <= 2


def test_invalid_config():
    with pytest.raises(ValueError):
        TokenBucketLimiter(rate=0, burst=1)


@pytest.fixture
def limited(tmp_path):
    clock = FakeClock()
    app = create_app(db_path=str(tmp_path / "rl.db"), seed_dir=str(DATA), seed_tenant="lcpa",
                     api_keys="k1:lcpa,k2:lcpa", rate_limit=(1, 3), rate_limit_clock=clock)
    with TestClient(app) as c:
        yield c, clock


URL = "/v1/tenants/lcpa/members/SYN-M-799295"


def test_api_returns_429_with_retry_after(limited):
    c, clock = limited
    h = {"X-API-Key": "k1"}
    codes = [c.get(URL, headers=h).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = c.get(URL, headers=h)
    assert r.headers["Retry-After"] == "1" and r.headers["X-RateLimit-Remaining"] == "0"
    clock.t += 1
    ok = c.get(URL, headers=h)
    assert ok.status_code == 200 and ok.headers["X-RateLimit-Limit"] == "3"


def test_limit_is_per_api_key(limited):
    c, _ = limited
    for _ in range(3):
        c.get(URL, headers={"X-API-Key": "k1"})
    assert c.get(URL, headers={"X-API-Key": "k1"}).status_code == 429
    assert c.get(URL, headers={"X-API-Key": "k2"}).status_code == 200


def test_ops_endpoints_are_never_limited(limited):
    c, _ = limited
    for _ in range(10):
        c.get(URL, headers={"X-API-Key": "k1"})
    assert all(c.get(p).status_code == 200 for p in ["/healthz", "/readyz", "/admin/status", "/metrics"] * 3)
    assert 'route="rate_limited",status="429"' in c.get("/metrics").text


def test_rejected_outcome_is_not_persisted_and_retry_is_idempotent(limited):
    c, clock = limited
    h = {"X-API-Key": "k1", "Idempotency-Key": "rl-1"}
    body = {"mbr_id": "SYN-M-855440", "outcome": "reached", "contacted_at": "2026-12-30T15:00:00Z"}
    for _ in range(3):
        c.get(URL, headers={"X-API-Key": "k1"})
    assert c.post("/v1/tenants/lcpa/outcomes", json=body, headers=h).status_code == 429
    assert c.get("/admin/status").json()["tenants"]["lcpa"]["outcomes"] == 0
    clock.t += 1
    assert c.post("/v1/tenants/lcpa/outcomes", json=body, headers=h).status_code == 201
    clock.t += 1
    assert c.post("/v1/tenants/lcpa/outcomes", json=body, headers=h).status_code == 200
    assert c.get("/admin/status").json()["tenants"]["lcpa"]["outcomes"] == 1


def test_spoofed_forwarded_for_cannot_bypass_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUST_PROXY", "true")
    clock = FakeClock()
    app = create_app(db_path=str(tmp_path / "xff.db"), seed_dir=str(DATA), seed_tenant="lcpa", api_keys="",
                     rate_limit=(1, 2), rate_limit_clock=clock)
    with TestClient(app) as c:
        # The client forges the left part; the proxy appends the real IP (203.0.113.7) on the right.
        codes = [c.get(URL, headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.7"}).status_code for i in range(4)]
        assert codes == [200, 200, 429, 429]
        # A genuinely different client (different proxy-appended IP) has its own bucket.
        assert c.get(URL, headers={"X-Forwarded-For": "198.51.100.9"}).status_code == 200
