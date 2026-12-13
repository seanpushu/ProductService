"""PostgresCartStore (CART_BACKEND=postgres, the SDE-02 baseline) on a real PostgreSQL.

Same contract as the Redis store: limits, sliding expiry, and no lost update when requests
for one cart race (the per-owner advisory lock plays the role of the Lua script).
"""

from __future__ import annotations

import os
import threading
import uuid

import pytest
from sqlalchemy import create_engine, delete, text
from sqlalchemy.orm import sessionmaker

from app.cart.store import CART_FULL, OK, QUANTITY_LIMIT, Line, PostgresCartStore

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")

RUN = f"pgcart-{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def store():
    from app.db import Base
    from app.models import CartItem

    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_size=12, max_overflow=0)
    Base.metadata.create_all(engine)
    make = sessionmaker(bind=engine, expire_on_commit=False)
    yield PostgresCartStore(make, ttl_seconds=3600, max_lines=5, max_quantity=10)
    with make() as s:
        s.execute(delete(CartItem).where(CartItem.owner.like(f"{RUN}%")))
        s.commit()
    engine.dispose()


def _line() -> Line:
    return Line(uuid.uuid4(), None)


def test_add_read_update_remove(store):
    owner, line = f"{RUN}-a", _line()
    assert store.add(owner, line, 2).status == OK
    assert store.add(owner, line, 3).quantity == 5
    snap = store.read(owner)
    assert snap.lines == {line.line_id: 5} and snap.ttl_seconds == 3600
    assert store.set_quantity(owner, line, 7) is True
    assert store.read(owner).lines[line.line_id] == 7
    assert store.remove(owner, line) is True
    assert store.read(owner).lines == {} and store.read(owner).ttl_seconds == 0
    assert store.set_quantity(owner, line, 1) is False  # never resurrect a removed line


def test_limits(store):
    owner = f"{RUN}-b"
    lines = [_line() for _ in range(6)]
    assert [store.add(owner, ln, 1).status for ln in lines[:5]] == [OK] * 5
    assert store.add(owner, lines[5], 1).status == CART_FULL
    over = store.add(owner, lines[0], 10)
    assert over.status == QUANTITY_LIMIT and over.quantity == 1


def test_expired_lines_are_gone(store):
    owner, line = f"{RUN}-c", _line()
    store.add(owner, line, 1)
    with store._sessions() as s:
        s.execute(text("UPDATE cart_items SET expires_at = now() - interval '1 second' WHERE owner = :o"), {"o": owner})
        s.commit()
    assert store.read(owner).lines == {}
    assert store.add(owner, line, 1).quantity == 1  # an expired line starts again from zero


def test_concurrent_adds_lose_nothing_and_respect_the_line_limit(store):
    owner = f"{RUN}-d"
    same = _line()
    others = [_line() for _ in range(8)]
    barrier = threading.Barrier(16)
    results: list[tuple[str, int]] = []
    lock = threading.Lock()

    def add(line: Line) -> None:
        barrier.wait()
        result = store.add(owner, line, 1)
        with lock:
            results.append((line.line_id, result.status))

    threads = [threading.Thread(target=add, args=(same,)) for _ in range(8)]
    threads += [threading.Thread(target=add, args=(ln,)) for ln in others]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    snap = store.read(owner)
    accepted = [line_id for line_id, status in results if status == OK]
    assert len(snap.lines) <= 5  # never more lines than the limit, however the race went
    assert set(snap.lines) == set(accepted)  # every accepted line is there, nothing else
    assert snap.lines.get(same.line_id, 0) == accepted.count(same.line_id)  # no lost increment
