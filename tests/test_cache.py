"""Redis cache behaviour against a real Redis / Valkey server.

Runs only when TEST_REDIS_URL is set (CI starts a Valkey service container), e.g.

    TEST_REDIS_URL=redis://localhost:6379/0 pytest tests/test_cache.py

Every test uses its own random key prefix and deletes only those keys afterwards,
so the tests never read or remove anything else in that Redis database.
"""

import os
import threading
import time
import uuid

import pytest
import redis
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.cache import EMPTY_MARKER, HIT, MISS, ProductCache, get_cache
from app.db import Base, get_db
from app.main import app

REDIS_URL = os.getenv("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL not set")


@pytest.fixture()
def redis_client():
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    yield client
    client.close()


@pytest.fixture()
def cache(redis_client):
    prefix = f"pstest-{uuid.uuid4().hex[:8]}:"
    product_cache = ProductCache(redis_client, prefix=prefix, double_delete_ms=0)
    yield product_cache
    keys = list(redis_client.scan_iter(f"{prefix}*"))
    if keys:
        redis_client.delete(*keys)


@pytest.fixture()
def client(cache):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_cache] = lambda: cache
    yield TestClient(app)
    app.dependency_overrides.clear()


def _create(client, name="Mug", price=1299) -> str:
    r = client.post("/products", json={"name": name, "price_cents": price})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _db_loads(cache: ProductCache) -> int:
    return cache.stats()["counters"].get("db_loads", 0)


# -- hit / miss ----------------------------------------------------------------------


def test_first_read_misses_then_hits_with_the_same_body(client, cache):
    pid = _create(client)
    first = client.get(f"/products/{pid}")
    second = client.get(f"/products/{pid}")
    assert first.status_code == second.status_code == 200
    assert first.headers["X-Cache"] == MISS
    assert second.headers["X-Cache"] == HIT
    assert first.json() == second.json()
    assert _db_loads(cache) == 1


def test_list_is_cached_per_page(client, cache):
    _create(client, "A")
    _create(client, "B")
    assert client.get("/products?limit=1").headers["X-Cache"] == MISS
    assert client.get("/products?limit=1").headers["X-Cache"] == HIT
    assert client.get("/products?limit=2").headers["X-Cache"] == MISS  # different page, different key
    body = client.get("/products?limit=2").json()
    assert body["total"] == 2 and len(body["items"]) == 2


def test_ttl_is_base_plus_random_jitter(client, cache, redis_client):
    pid = _create(client)
    client.get(f"/products/{pid}")
    ttl = redis_client.ttl(cache.item_key(pid))
    assert 300 - 2 <= ttl <= 360
    assert len({cache.ttl() for _ in range(200)}) > 1  # keys written together do not expire together


# -- writes invalidate -------------------------------------------------------------------


def test_price_change_is_visible_on_the_next_read(client):
    pid = _create(client, price=1299)
    client.get(f"/products/{pid}")
    assert client.get(f"/products/{pid}").json()["price_cents"] == 1299  # served from cache

    assert client.put(f"/products/{pid}", json={"price_cents": 999}).status_code == 200

    after = client.get(f"/products/{pid}")
    assert after.headers["X-Cache"] == MISS  # the write deleted the cached copy
    assert after.json()["price_cents"] == 999
    again = client.get(f"/products/{pid}")
    assert again.headers["X-Cache"] == HIT and again.json()["price_cents"] == 999


def test_writes_retire_every_list_page(client, cache, redis_client):
    pid = _create(client, "Old")
    client.get("/products")
    assert client.get("/products").headers["X-Cache"] == HIT
    version = redis_client.get(cache.list_version_key)

    assert client.delete(f"/products/{pid}").status_code == 204
    assert redis_client.get(cache.list_version_key) == str(int(version) + 1)
    page = client.get("/products")
    assert page.headers["X-Cache"] == MISS
    assert pid not in {p["id"] for p in page.json()["items"]}

    new_id = _create(client, "New")
    page = client.get("/products")
    assert page.headers["X-Cache"] == MISS
    assert new_id in {p["id"] for p in page.json()["items"]}


# -- penetration: unknown ids -------------------------------------------------------------


def test_unknown_id_is_cached_as_empty_for_sixty_seconds(client, cache, redis_client):
    missing = str(uuid.uuid4())
    first = client.get(f"/products/{missing}")
    assert first.status_code == 404 and first.headers["X-Cache"] == MISS
    key = cache.item_key(missing)
    assert redis_client.get(key) == EMPTY_MARKER
    assert 0 < redis_client.ttl(key) <= 60

    for _ in range(5):
        r = client.get(f"/products/{missing}")
        assert r.status_code == 404 and r.headers["X-Cache"] == HIT
    assert _db_loads(cache) == 1


# -- breakdown: concurrent rebuilds -----------------------------------------------------------


def _concurrent(cache: ProductCache, key: str, body: str | None, workers: int = 20):
    calls = 0
    calls_lock = threading.Lock()
    start = threading.Barrier(workers)

    def loader():
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.2)  # a slow query: everyone else arrives while it runs
        return body

    results = []
    results_lock = threading.Lock()

    def worker():
        start.wait()
        result = cache.get_or_load(key, loader)
        with results_lock:
            results.append(result)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    return calls, results


def test_concurrent_cold_reads_query_the_database_once(cache):
    calls, results = _concurrent(cache, cache.item_key("hot"), '{"id": "hot"}')
    assert calls == 1
    assert len(results) == 20
    assert all(r.body == '{"id": "hot"}' for r in results)
    assert sorted(r.status for r in results).count(MISS) == 1


def test_expired_hot_key_is_rebuilt_by_one_request(cache, redis_client):
    key = cache.item_key("expiring")
    redis_client.set(key, '{"v": 1}', px=50)
    time.sleep(0.1)  # the key has just expired
    calls, results = _concurrent(cache, key, '{"v": 2}')
    assert calls == 1
    assert {r.body for r in results} == {'{"v": 2}'}


def test_concurrent_reads_of_an_unknown_id_query_the_database_once(cache, redis_client):
    key = cache.item_key(uuid.uuid4())
    calls, results = _concurrent(cache, key, None)
    assert calls == 1
    assert all(r.body is None for r in results)
    assert redis_client.get(key) == EMPTY_MARKER


def test_lock_is_released_after_the_rebuild(cache, redis_client):
    key = cache.item_key("lock-check")
    cache.get_or_load(key, lambda: '{"ok": true}')
    assert redis_client.exists(f"{cache.prefix}lock:{key}") == 0


def test_waiters_fall_back_to_the_database_if_the_owner_never_finishes(redis_client):
    prefix = f"pstest-{uuid.uuid4().hex[:8]}:"
    cache = ProductCache(redis_client, prefix=prefix, lock_wait_ms=100, double_delete_ms=0)
    key = cache.item_key("stuck")
    redis_client.set(f"{prefix}lock:{key}", "someone-else", px=5000)  # an owner that died mid-rebuild
    try:
        result = cache.get_or_load(key, lambda: '{"from": "db"}')
        assert result.body == '{"from": "db"}' and result.status == MISS
        assert cache.stats()["counters"]["lock_timeouts"] == 1
    finally:
        redis_client.delete(*list(redis_client.scan_iter(f"{prefix}*")))


def test_cache_stats_endpoint_reports_counters(client):
    pid = _create(client)
    client.get(f"/products/{pid}")
    client.get(f"/products/{pid}")
    stats = client.get("/cache/stats").json()
    assert stats["enabled"] is True
    assert stats["counters"]["hits"] >= 1 and stats["counters"]["db_loads"] >= 1
