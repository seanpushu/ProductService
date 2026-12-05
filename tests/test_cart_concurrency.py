"""Concurrency: why the cart is a Hash changed by Lua scripts (Session 15, "lost update").

Each test starts N threads that are released at the same moment by a barrier, so the
interleaving the lecture drew (both requests read before either writes) happens every run
instead of by luck.

  naive JSON  GET whole cart -> edit -> SET whole cart      later writers overwrite earlier ones
  naive limit HLEN < max ? -> HSET                          everyone passes the check, limit broken
  CartStore   one Lua script per operation                  no update lost, limits hold

    TEST_REDIS_URL=redis://localhost:6379/0 pytest tests/test_cart_concurrency.py -s
"""

import json
import os
import threading
import uuid

import pytest
import redis

from app.cart.store import CART_FULL, OK, QUANTITY_LIMIT, CartStore, Line

REDIS_URL = os.getenv("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL not set")

N = 20


@pytest.fixture()
def redis_client():
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True, max_connections=64)
    prefix = f"cartrace-{uuid.uuid4().hex[:8]}:"
    client.test_prefix = prefix
    yield client
    for key in client.scan_iter(f"{prefix}*"):
        client.delete(key)
    client.close()


def run_together(n, work):
    """Run work(i) in n threads that all start at once; return the results in order."""
    barrier = threading.Barrier(n)
    results = [None] * n
    errors = []

    def runner(i):
        try:
            barrier.wait()
            results[i] = work(i)
        except Exception as exc:  # pragma: no cover - surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=runner, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    return results


def test_naive_json_cart_loses_updates(redis_client):
    """The version from class: the whole cart is one JSON string."""
    key = f"{redis_client.test_prefix}json"
    read_done = threading.Barrier(N)

    def add_one(i):
        cart = json.loads(redis_client.get(key) or "{}")  # 1. read the whole cart
        read_done.wait()  # every request has read the same old cart (the lecture's interleaving)
        cart[f"product-{i}"] = 1  # 2. change it in Python
        redis_client.set(key, json.dumps(cart))  # 3. write the whole cart back

    run_together(N, add_one)
    survivors = json.loads(redis_client.get(key))
    print(f"\nnaive JSON cart: {N} concurrent adds of different products -> {len(survivors)} left")
    assert len(survivors) < N  # updates were lost (normally only the last writer's item survives)


def test_naive_limit_check_is_broken(redis_client):
    """Check-then-write in two round trips: every request sees room, the limit is exceeded."""
    key = f"{redis_client.test_prefix}naive-limit"
    max_lines = 5
    checked = threading.Barrier(N)

    def add_one(i):
        has_room = redis_client.hlen(key) < max_lines
        checked.wait()
        if has_room:
            redis_client.hset(key, f"product-{i}", 1)

    run_together(N, add_one)
    lines = redis_client.hlen(key)
    print(f"naive limit check: max {max_lines} lines, {N} concurrent adds -> {lines} lines")
    assert lines > max_lines


def test_hash_with_lua_keeps_every_add(redis_client):
    store = CartStore(redis_client, prefix=redis_client.test_prefix, max_lines=50, max_quantity=10)
    products = [uuid.uuid4() for _ in range(N)]
    results = run_together(N, lambda i: store.add("alice", Line(products[i], None), 1))
    lines = store.read("alice").lines
    print(f"Hash + Lua: {N} concurrent adds of different products -> {len(lines)} lines")
    assert all(r.status == OK for r in results)
    assert set(lines) == {str(p) for p in products}


def test_same_line_increments_are_not_lost_and_cap_holds(redis_client):
    store = CartStore(redis_client, prefix=redis_client.test_prefix, max_quantity=10)
    line = Line(uuid.uuid4(), None)
    results = run_together(30, lambda i: store.add("alice", line, 1))
    statuses = [r.status for r in results]
    quantity = store.read("alice").lines[line.line_id]
    print(f"Hash + Lua: 30 concurrent '+1' on one line, max 10 -> quantity {quantity}, "
          f"{statuses.count(OK)} accepted, {statuses.count(QUANTITY_LIMIT)} refused")
    assert quantity == 10
    assert statuses.count(OK) == 10 and statuses.count(QUANTITY_LIMIT) == 20


def test_max_lines_holds_under_concurrency(redis_client):
    store = CartStore(redis_client, prefix=redis_client.test_prefix, max_lines=5)
    results = run_together(N, lambda i: store.add("alice", Line(uuid.uuid4(), None), 1))
    statuses = [r.status for r in results]
    lines = store.read("alice").lines
    print(f"Hash + Lua: max 5 lines, {N} concurrent adds -> {len(lines)} lines, "
          f"{statuses.count(CART_FULL)} refused with CART_FULL")
    assert len(lines) == 5
    assert statuses.count(OK) == 5 and statuses.count(CART_FULL) == N - 5


def test_update_racing_delete_never_resurrects(redis_client):
    """A quantity change and a delete of the same line arrive together.

    Either order must end with the line gone: delete-then-update finds nothing to update
    (the script checks HEXISTS), update-then-delete removes the updated line.  A plain HSET
    for the update would bring a deleted line back.
    """
    store = CartStore(redis_client, prefix=redis_client.test_prefix)
    lines = [Line(uuid.uuid4(), None) for _ in range(N // 2)]
    untouched = Line(uuid.uuid4(), None)
    for line in lines + [untouched]:
        store.add("alice", line, 1)

    def work(i):
        line = lines[i // 2]
        return store.remove("alice", line) if i % 2 == 0 else store.set_quantity("alice", line, 3)

    run_together(N, work)
    remaining = store.read("alice").lines
    assert remaining == {untouched.line_id: 1}
