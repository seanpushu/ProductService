"""Redis cache in front of the product read endpoints (Session 14).

Pattern: cache-aside.

    read   GET key ── hit ──────────────────────────────▶ respond (X-Cache: HIT)
              └─ miss ─▶ SET lock NX PX ── won ─▶ DB ─▶ SET key EX ttl ─▶ respond (MISS)
                                   └─ lost ─▶ poll key for a moment ─▶ respond (HIT)
    write  DB commit ─▶ DEL item key + INCR list version (all list pages go stale at once)

Keys (prefix ``product:v1:``)::

    item:{id}                                   ProductOut JSON, or "__none__" for an unknown id
    list:ver                                    integer, bumped by every write
    list:{ver}:{inactive}:{limit}:{offset}      ProductList JSON
    lock:{key}                                  mutex while one request rebuilds ``key``

The three classic cache failures and what this module does about them:

* penetration (穿透): requests for ids that do not exist would all reach the DB.
  The miss is cached as an empty marker for ``null_ttl`` (60 s).
* breakdown (击穿): a hot key expires and many requests rebuild it at once.
  Only the request holding ``lock:{key}`` reads the DB; the others wait for its result.
* avalanche (雪崩): many keys written together expire together.
  Every TTL is ``base_ttl`` plus a random 0..``ttl_jitter`` seconds.

Redis is an optimisation, never a dependency: when it is disabled, unreachable or
slow (short socket timeouts), the endpoint reads the DB directly and answers with
``X-Cache: BYPASS``.  After a Redis error the cache stays out of the request path for
``retry_after_failure`` seconds so an outage does not add a timeout to every request.
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import redis

HIT = "HIT"
MISS = "MISS"
BYPASS = "BYPASS"

# Stored for ids that do not exist (penetration guard).  Never valid product JSON.
EMPTY_MARKER = "__none__"

# Delete the lock only if we still own it (a slow request must not release someone else's lock).
_RELEASE_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

log = logging.getLogger("productservice.cache")
if not log.handlers:  # uvicorn configures only its own loggers; one JSON line per event to stdout
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return default if raw is None or raw.strip() == "" else float(raw)


@dataclass(frozen=True)
class CacheResult:
    """``body`` is the JSON text to return, or None when the product does not exist."""

    body: str | None
    status: str


class ProductCache:
    def __init__(
        self,
        client: redis.Redis | None,
        *,
        enabled: bool = True,
        prefix: str = "product:v1:",
        base_ttl: int = 300,
        ttl_jitter: int = 60,
        null_ttl: int = 60,
        lock_ttl_ms: int = 3000,
        lock_wait_ms: int = 2000,
        poll_interval_ms: int = 20,
        retry_after_failure: float = 5.0,
        double_delete_ms: int = 500,
    ) -> None:
        self.client = client
        self.enabled = enabled and client is not None
        self.prefix = prefix
        self.base_ttl = base_ttl
        self.ttl_jitter = ttl_jitter
        self.null_ttl = null_ttl
        self.lock_ttl_ms = lock_ttl_ms
        self.lock_wait_ms = lock_wait_ms
        self.poll_interval = poll_interval_ms / 1000
        self.retry_after_failure = retry_after_failure
        self.double_delete_ms = double_delete_ms
        self._down_until = 0.0
        self._stats: dict[str, int] = {}
        self._stats_lock = threading.Lock()
        self._release = client.register_script(_RELEASE_LOCK) if client is not None else None

    # -- construction ---------------------------------------------------------------

    @classmethod
    def from_env(cls) -> "ProductCache":
        """REDIS_URL + PRODUCT_CACHE_ENABLED decide whether the cache is in the request path."""
        url = os.getenv("REDIS_URL", "").strip()
        enabled = _env_bool("PRODUCT_CACHE_ENABLED", False)
        client = None
        if url and enabled:
            timeout = _env_float("REDIS_TIMEOUT_SECONDS", 0.25)
            client = redis.Redis.from_url(
                url,
                socket_connect_timeout=timeout,
                socket_timeout=timeout,
                decode_responses=True,
                health_check_interval=30,
            )
        cache = cls(
            client,
            enabled=enabled,
            base_ttl=int(_env_float("PRODUCT_CACHE_TTL_SECONDS", 300)),
            ttl_jitter=int(_env_float("PRODUCT_CACHE_TTL_JITTER_SECONDS", 60)),
            null_ttl=int(_env_float("PRODUCT_CACHE_NULL_TTL_SECONDS", 60)),
        )
        log.info(json.dumps({"event": "product_cache_config", "enabled": cache.enabled, "redis_configured": bool(url)}))
        return cache

    # -- keys -----------------------------------------------------------------------

    def item_key(self, product_id: uuid.UUID | str) -> str:
        return f"{self.prefix}item:{product_id}"

    @property
    def list_version_key(self) -> str:
        return f"{self.prefix}list:ver"

    def list_key(self, version: str, include_inactive: bool, limit: int, offset: int) -> str:
        return f"{self.prefix}list:{version}:{int(include_inactive)}:{limit}:{offset}"

    def ttl(self) -> int:
        """Base TTL plus random jitter, so keys written together do not expire together."""
        return self.base_ttl + random.randint(0, self.ttl_jitter)

    # -- bookkeeping ----------------------------------------------------------------

    def _count(self, name: str) -> None:
        with self._stats_lock:
            self._stats[name] = self._stats.get(name, 0) + 1

    def stats(self) -> dict[str, object]:
        with self._stats_lock:
            counters = dict(self._stats)
        return {
            "enabled": self.enabled,
            "redis_available": self.enabled and time.monotonic() >= self._down_until,
            "counters": counters,
        }

    def _available(self) -> bool:
        return self.enabled and time.monotonic() >= self._down_until

    def _trip(self, operation: str, exc: Exception) -> None:
        first = time.monotonic() >= self._down_until
        self._down_until = time.monotonic() + self.retry_after_failure
        self._count("redis_errors")
        if first:
            log.warning(json.dumps({
                "event": "product_cache_unavailable",
                "operation": operation,
                "error": type(exc).__name__,
                "retry_in_seconds": self.retry_after_failure,
            }))

    def _load(self, key: str, loader: Callable[[], str | None]) -> str | None:
        """The only place the database is read on the cached paths (counted and logged)."""
        body = loader()
        self._count("db_loads")
        log.info(json.dumps({"event": "product_db_load", "key": key, "found": body is not None}))
        return body

    # -- reads ----------------------------------------------------------------------

    def get_or_load(self, key: str, loader: Callable[[], str | None]) -> CacheResult:
        if not self._available():
            self._count("bypass")
            return CacheResult(self._load(key, loader), BYPASS)
        try:
            cached = self.client.get(key)
        except redis.RedisError as exc:
            self._trip("get", exc)
            self._count("bypass")
            return CacheResult(self._load(key, loader), BYPASS)
        if cached is not None:
            self._count("hits")
            return CacheResult(None if cached == EMPTY_MARKER else cached, HIT)
        return self._rebuild(key, loader)

    def _rebuild(self, key: str, loader: Callable[[], str | None]) -> CacheResult:
        lock_key = f"{self.prefix}lock:{key}"
        token = uuid.uuid4().hex
        try:
            owner = self.client.set(lock_key, token, nx=True, px=self.lock_ttl_ms)
        except redis.RedisError as exc:
            self._trip("lock", exc)
            self._count("bypass")
            return CacheResult(self._load(key, loader), BYPASS)

        if owner:
            try:
                # Another request may have filled the key between our GET and SET NX.
                cached = self.client.get(key)
                if cached is not None:
                    self._count("hits")
                    return CacheResult(None if cached == EMPTY_MARKER else cached, HIT)
                body = self._load(key, loader)
                if body is None:
                    self.client.set(key, EMPTY_MARKER, ex=self.null_ttl)
                else:
                    self.client.set(key, body, ex=self.ttl())
                self._count("misses")
                return CacheResult(body, MISS)
            except redis.RedisError as exc:
                self._trip("fill", exc)
                self._count("bypass")
                return CacheResult(self._load(key, loader), BYPASS)
            finally:
                try:
                    self._release(keys=[lock_key], args=[token])
                except redis.RedisError:
                    pass  # the lock expires on its own after lock_ttl_ms

        # Someone else is reading the DB for this key: wait for their result instead.
        self._count("lock_waits")
        deadline = time.monotonic() + self.lock_wait_ms / 1000
        while time.monotonic() < deadline:
            time.sleep(self.poll_interval)
            try:
                cached = self.client.get(key)
            except redis.RedisError as exc:
                self._trip("wait", exc)
                break
            if cached is not None:
                self._count("hits")
                return CacheResult(None if cached == EMPTY_MARKER else cached, HIT)
        # The owner is too slow or failed: answer from the DB rather than fail the request.
        self._count("lock_timeouts")
        return CacheResult(self._load(key, loader), MISS)

    def list_version(self) -> str:
        """Current list version; part of every list key.  "0" until the first write."""
        if not self._available():
            return "0"
        try:
            return self.client.get(self.list_version_key) or "0"
        except redis.RedisError as exc:
            self._trip("version", exc)
            return "0"

    # -- writes ---------------------------------------------------------------------

    def invalidate(self, product_id: uuid.UUID | str) -> None:
        """Call only after the DB transaction committed: delete the item, retire every list page.

        Tried even while the cache is marked unavailable, so a recovered Redis never keeps
        a value the database already changed.  A failure is logged; the stale entry then
        lives at most one TTL.  A second delete after ``double_delete_ms`` covers a reader
        that loaded the old row just before the commit and wrote it back just after it.
        """
        if not self.enabled:
            return
        key = self.item_key(product_id)
        try:
            pipe = self.client.pipeline(transaction=False)
            pipe.delete(key)
            pipe.incr(self.list_version_key)
            pipe.execute()
            self._count("invalidations")
            log.info(json.dumps({"event": "product_cache_invalidate", "key": key}))
        except redis.RedisError as exc:
            self._trip("invalidate", exc)
            log.error(json.dumps({"event": "product_cache_invalidate_failed", "key": key, "error": type(exc).__name__}))
            return
        if self.double_delete_ms > 0:
            timer = threading.Timer(self.double_delete_ms / 1000, self._delete_quietly, args=(key,))
            timer.daemon = True
            timer.start()

    def _delete_quietly(self, key: str) -> None:
        try:
            self.client.delete(key)
        except redis.RedisError:
            pass


_cache: ProductCache | None = None
_cache_lock = threading.Lock()


def get_cache() -> ProductCache:
    """FastAPI dependency: one cache per process, built from the environment on first use."""
    global _cache
    if _cache is None:
        with _cache_lock:
            if _cache is None:
                _cache = ProductCache.from_env()
    return _cache
