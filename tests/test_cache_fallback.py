"""Graceful degradation: no Redis configured, or Redis unreachable.

Needs no Redis server, so it runs everywhere (also without TEST_REDIS_URL).
"""

import pytest
import redis
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.cache import BYPASS, ProductCache, get_cache
from app.db import Base, get_db
from app.main import app


def _client(cache: ProductCache) -> TestClient:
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
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


def test_disabled_cache_reads_the_database_and_says_bypass():
    client = _client(ProductCache(None, enabled=False))
    pid = client.post("/products", json={"name": "Cap", "price_cents": 500}).json()["id"]
    r = client.get(f"/products/{pid}")
    assert r.status_code == 200 and r.headers["X-Cache"] == BYPASS
    assert client.get("/products").headers["X-Cache"] == BYPASS
    missing = client.get("/products/00000000-0000-0000-0000-000000000000")
    assert missing.status_code == 404 and missing.headers["X-Cache"] == BYPASS


def test_unreachable_redis_degrades_to_the_database():
    # Port 1 on localhost: connection refused immediately; short timeouts keep the test fast.
    dead = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2, socket_timeout=0.2, decode_responses=True)
    cache = ProductCache(dead, retry_after_failure=30, double_delete_ms=0)
    client = _client(cache)

    pid = client.post("/products", json={"name": "Tote", "price_cents": 1500}).json()["id"]  # invalidate fails quietly
    first = client.get(f"/products/{pid}")
    assert first.status_code == 200 and first.headers["X-Cache"] == BYPASS
    assert first.json()["price_cents"] == 1500

    # Writes still succeed and reads see them (straight from the database).
    assert client.put(f"/products/{pid}", json={"price_cents": 1200}).status_code == 200
    assert client.get(f"/products/{pid}").json()["price_cents"] == 1200
    assert client.get("/products").headers["X-Cache"] == BYPASS

    stats = cache.stats()
    assert stats["redis_available"] is False
    assert stats["counters"]["redis_errors"] >= 1


def test_from_env_keeps_the_cache_off_unless_enabled(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.delenv("PRODUCT_CACHE_ENABLED", raising=False)
    assert ProductCache.from_env().enabled is False
    monkeypatch.setenv("PRODUCT_CACHE_ENABLED", "true")
    assert ProductCache.from_env().enabled is True
    monkeypatch.setenv("REDIS_URL", "")
    assert ProductCache.from_env().enabled is False
