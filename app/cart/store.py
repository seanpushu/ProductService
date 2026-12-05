"""Shopping cart kept in Redis (Session 15).

One Redis Hash per user::

    key    cart:{<user hash>}          (the braces are a hash tag: cluster-safe single slot)
    field  <product_id>                 a plain product
           <product_id>.<design_id>     the same product printed with one of the user's designs
    value  quantity (integer)

Why a Hash and not one JSON string per cart: changing one line touches one field, and two
requests that change *different* lines never overwrite each other.  The JSON-string version
(GET whole cart -> edit in Python -> SET whole cart) loses updates under concurrency; see
tests/test_cart_concurrency.py, which reproduces that.

Every operation that has to read before it writes runs as one Lua script, so nothing can
run between the read and the write:

* add     – "is this line new? is the cart full? is the quantity over the limit?" + write
* set     – change a quantity only if the line still exists (never resurrect a deleted line)
* remove  – delete a line, keep the TTL of what is left
* read    – return all lines and slide the TTL (an active cart does not expire)

Prices are deliberately *not* stored: the cart keeps only what the user chose.  The current,
trusted price is looked up from the database whenever the cart is shown, and must be checked
again at checkout.

The cart lives only in Redis (the homework asks for that).  The TTL (default 7 days, refreshed
on every cart request) is the cart's whole lifetime here; a production system would also
persist carts to PostgreSQL and reload them after expiry.
"""

from __future__ import annotations

import hashlib
import os
import threading
import uuid
from dataclasses import dataclass

import redis

DEFAULT_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_MAX_LINES = 20
DEFAULT_MAX_QUANTITY = 10

# Return codes shared by the scripts.
OK = 1
NOT_FOUND = -1
CART_FULL = -2
QUANTITY_LIMIT = -3

# KEYS[1] cart hash. ARGV: line, delta, max_quantity, max_lines, ttl_seconds
_ADD = """
local current = redis.call('HGET', KEYS[1], ARGV[1])
if not current then
    if redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[4]) then
        return {-2, 0}
    end
    current = 0
else
    current = tonumber(current)
end
local new = current + tonumber(ARGV[2])
if new > tonumber(ARGV[3]) then
    return {-3, current}
end
redis.call('HSET', KEYS[1], ARGV[1], new)
redis.call('EXPIRE', KEYS[1], ARGV[5])
return {1, new}
"""

# KEYS[1] cart hash. ARGV: line, quantity, ttl_seconds
_SET = """
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 0 then
    return -1
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""

# KEYS[1] cart hash. ARGV: line, ttl_seconds
_REMOVE = """
local removed = redis.call('HDEL', KEYS[1], ARGV[1])
if redis.call('EXISTS', KEYS[1]) == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return removed
"""

# KEYS[1] cart hash. ARGV: ttl_seconds.  Returns {ttl, field1, qty1, field2, qty2, ...}
_READ = """
local items = redis.call('HGETALL', KEYS[1])
if #items == 0 then
    return {0}
end
redis.call('EXPIRE', KEYS[1], ARGV[1])
local out = {tonumber(ARGV[1])}
for i = 1, #items do
    out[#out + 1] = items[i]
end
return out
"""


class CartUnavailable(Exception):
    """Redis is not configured or did not answer."""


@dataclass(frozen=True)
class Line:
    product_id: uuid.UUID
    design_id: uuid.UUID | None

    @property
    def line_id(self) -> str:
        return str(self.product_id) if self.design_id is None else f"{self.product_id}.{self.design_id}"

    @classmethod
    def parse(cls, line_id: str) -> "Line":
        """Inverse of line_id.  Raises ValueError for anything that is not 1 or 2 UUIDs."""
        parts = line_id.split(".")
        if len(parts) not in (1, 2):
            raise ValueError("bad line id")
        product_id = uuid.UUID(parts[0])
        design_id = uuid.UUID(parts[1]) if len(parts) == 2 else None
        line = cls(product_id, design_id)
        if line.line_id != line_id:  # canonical form only (lower-case, hyphenated)
            raise ValueError("bad line id")
        return line


@dataclass(frozen=True)
class AddResult:
    status: int
    quantity: int


@dataclass(frozen=True)
class Snapshot:
    lines: dict[str, int]
    ttl_seconds: int


def user_key(issuer: str, sub: str) -> str:
    """Stable, non-reversible id for a Cognito user (same idea as the AI rate limiter)."""
    return hashlib.sha256(f"{issuer}|{sub}".encode()).hexdigest()[:32]


class CartStore:
    def __init__(
        self,
        client: redis.Redis | None,
        *,
        prefix: str = "cart:",
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_lines: int = DEFAULT_MAX_LINES,
        max_quantity: int = DEFAULT_MAX_QUANTITY,
    ) -> None:
        self.client = client
        self.prefix = prefix
        self.ttl_seconds = ttl_seconds
        self.max_lines = max_lines
        self.max_quantity = max_quantity
        if client is not None:
            self._add = client.register_script(_ADD)
            self._set = client.register_script(_SET)
            self._remove = client.register_script(_REMOVE)
            self._read = client.register_script(_READ)

    @classmethod
    def from_env(cls) -> "CartStore":
        url = os.getenv("REDIS_URL", "").strip()
        client = None
        if url:
            timeout = float(os.getenv("CART_REDIS_TIMEOUT_SECONDS", "1.0") or 1.0)
            client = redis.Redis.from_url(
                url,
                socket_connect_timeout=timeout,
                socket_timeout=timeout,
                decode_responses=True,
                health_check_interval=30,
            )
        return cls(
            client,
            ttl_seconds=int(os.getenv("CART_TTL_SECONDS", "") or DEFAULT_TTL_SECONDS),
            max_lines=int(os.getenv("CART_MAX_LINES", "") or DEFAULT_MAX_LINES),
            max_quantity=int(os.getenv("CART_MAX_QUANTITY", "") or DEFAULT_MAX_QUANTITY),
        )

    def key(self, owner: str) -> str:
        return f"{self.prefix}{{{owner}}}"

    def _call(self, script_name: str, owner: str, args: list[object]):
        if self.client is None:
            raise CartUnavailable("REDIS_URL is not configured")
        try:
            return getattr(self, script_name)(keys=[self.key(owner)], args=args)
        except redis.RedisError as exc:
            raise CartUnavailable(type(exc).__name__) from exc

    # -- operations --------------------------------------------------------------

    def add(self, owner: str, line: Line, quantity: int) -> AddResult:
        status, new_quantity = self._call(
            "_add", owner, [line.line_id, quantity, self.max_quantity, self.max_lines, self.ttl_seconds]
        )
        return AddResult(int(status), int(new_quantity))

    def set_quantity(self, owner: str, line: Line, quantity: int) -> bool:
        return int(self._call("_set", owner, [line.line_id, quantity, self.ttl_seconds])) == OK

    def remove(self, owner: str, line: Line) -> bool:
        return int(self._call("_remove", owner, [line.line_id, self.ttl_seconds])) == 1

    def read(self, owner: str) -> Snapshot:
        raw = self._call("_read", owner, [self.ttl_seconds])
        ttl = int(raw[0])
        pairs = raw[1:]
        lines = {pairs[i]: int(pairs[i + 1]) for i in range(0, len(pairs), 2)}
        return Snapshot(lines=lines, ttl_seconds=ttl)

    def clear(self, owner: str) -> None:
        if self.client is None:
            raise CartUnavailable("REDIS_URL is not configured")
        try:
            self.client.delete(self.key(owner))
        except redis.RedisError as exc:
            raise CartUnavailable(type(exc).__name__) from exc


_store: CartStore | None = None
_store_lock = threading.Lock()


def get_cart_store() -> CartStore:
    """FastAPI dependency: one store (one connection pool) per process."""
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = CartStore.from_env()
    return _store
