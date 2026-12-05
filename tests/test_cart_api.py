"""Cart API end to end against a real Redis / Valkey (CI starts a Valkey service container).

    TEST_REDIS_URL=redis://localhost:6379/0 pytest tests/test_cart_api.py

Products live in an in-memory SQLite database.  The caller's identity is faked from the
bearer token ("Bearer alice" -> user alice); token verification itself is tested in
test_cart_unit.py.  DesignService is replaced by a fake that knows which designs belong
to whom.  Every test uses its own random key prefix and removes only its own keys.
"""

import os
import time
import uuid

import pytest
import redis
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import Identity, bearer_token, current_identity
from app.cart.designs import NOT_FOUND, OWNED, UNAVAILABLE, get_design_checker
from app.cart.store import CartStore, Line, get_cart_store, user_key
from app.db import Base, get_db
from app.main import app
from app.models import Product

REDIS_URL = os.getenv("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL not set")

ISSUER = "https://issuer.test"


class FakeDesigns:
    """Stands in for DesignService: design id -> owner token."""

    def __init__(self):
        self.owners: dict[uuid.UUID, str] = {}
        self.down = False
        self.calls = 0

    def check(self, design_id, token):
        self.calls += 1
        if self.down:
            return UNAVAILABLE
        return OWNED if self.owners.get(design_id) == token else NOT_FOUND


@pytest.fixture()
def redis_client():
    client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    yield client
    client.close()


@pytest.fixture()
def store(redis_client):
    prefix = f"carttest-{uuid.uuid4().hex[:8]}:"
    cart_store = CartStore(redis_client, prefix=prefix, ttl_seconds=3600, max_lines=3, max_quantity=5)
    yield cart_store
    keys = list(redis_client.scan_iter(f"{prefix}*"))
    if keys:
        redis_client.delete(*keys)


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.fixture()
def products(db_session):
    with db_session() as db:
        rows = [
            Product(name="Classic Tee", price_cents=1999, status="ACTIVE"),
            Product(name="Mug", price_cents=1499, status="ACTIVE"),
            Product(name="Hoodie", price_cents=3999, status="ACTIVE"),
            Product(name="Tote", price_cents=1599, status="ACTIVE"),
            Product(name="Retired Cap", price_cents=1799, status="INACTIVE"),
        ]
        db.add_all(rows)
        db.commit()
        return {p.name: str(p.id) for p in rows}


@pytest.fixture()
def designs():
    return FakeDesigns()


@pytest.fixture()
def client(store, db_session, designs):
    def override_get_db():
        db = db_session()
        try:
            yield db
        finally:
            db.close()

    def fake_identity(token: str = Depends(bearer_token)):
        return Identity(issuer=ISSUER, sub=token)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[current_identity] = fake_identity
    app.dependency_overrides[get_cart_store] = lambda: store
    app.dependency_overrides[get_design_checker] = lambda: designs
    yield TestClient(app)
    app.dependency_overrides.clear()


def as_user(name):
    return {"Authorization": f"Bearer {name}"}


def add(client, user, product_id, quantity=1, design_id=None):
    body = {"product_id": product_id, "quantity": quantity}
    if design_id:
        body["design_id"] = str(design_id)
    return client.post("/cart/items", json=body, headers=as_user(user))


def set_price(db_session, product_id, **fields):
    with db_session() as db:
        product = db.get(Product, uuid.UUID(product_id))
        for k, v in fields.items():
            setattr(product, k, v)
        db.commit()


# -- the happy path ----------------------------------------------------------------------


def test_empty_cart(client):
    r = client.get("/cart", headers=as_user("alice"))
    assert r.status_code == 200
    body = r.json()
    assert body["items"] == [] and body["subtotal_cents"] == 0 and body["expires_in_seconds"] == 0
    assert body["max_lines"] == 3 and body["max_quantity"] == 5


def test_add_merge_update_remove(client, products, store, redis_client):
    tee, mug = products["Classic Tee"], products["Mug"]

    r = add(client, "alice", tee)
    assert r.status_code == 200, r.text
    assert [(i["line_id"], i["quantity"]) for i in r.json()["items"]] == [(tee, 1)]

    # The identical product again: same line, quantity goes up (no duplicate line).
    r = add(client, "alice", tee, quantity=2)
    items = r.json()["items"]
    assert len(items) == 1 and items[0]["quantity"] == 3

    r = add(client, "alice", mug)
    body = r.json()
    assert body["item_count"] == 4
    assert body["subtotal_cents"] == 3 * 1999 + 1499
    assert body["expires_in_seconds"] == 3600

    # Stored as one Redis Hash: field = line id, value = quantity.
    key = store.key(user_key(ISSUER, "alice"))
    assert redis_client.type(key) == "hash"
    assert redis_client.hgetall(key) == {tee: "3", mug: "1"}

    r = client.patch(f"/cart/items/{tee}", json={"quantity": 5}, headers=as_user("alice"))
    assert r.status_code == 200
    assert {i["line_id"]: i["quantity"] for i in r.json()["items"]} == {tee: 5, mug: 1}

    r = client.delete(f"/cart/items/{mug}", headers=as_user("alice"))
    assert r.status_code == 200
    assert [i["line_id"] for i in r.json()["items"]] == [tee]
    # Deleting again is fine (idempotent).
    assert client.delete(f"/cart/items/{mug}", headers=as_user("alice")).status_code == 200

    assert client.delete("/cart", headers=as_user("alice")).status_code == 204
    assert client.get("/cart", headers=as_user("alice")).json()["items"] == []
    assert redis_client.exists(key) == 0


def test_carts_are_per_user(client, products):
    add(client, "alice", products["Mug"])
    assert client.get("/cart", headers=as_user("bob")).json()["items"] == []
    # Bob cannot change Alice's line: it is simply not in his cart.
    r = client.patch(f"/cart/items/{products['Mug']}", json={"quantity": 2}, headers=as_user("bob"))
    assert r.status_code == 404 and r.json()["code"] == "LINE_NOT_FOUND"


# -- backend validation: the client's request is input, not truth -------------------------


def test_unknown_and_inactive_products_are_rejected(client, products):
    r = add(client, "alice", str(uuid.uuid4()))
    assert r.status_code == 404 and r.json()["code"] == "PRODUCT_NOT_FOUND"
    r = add(client, "alice", products["Retired Cap"])
    assert r.status_code == 409 and r.json()["code"] == "PRODUCT_UNAVAILABLE"
    assert client.get("/cart", headers=as_user("alice")).json()["items"] == []


def test_only_your_own_design(client, products, designs):
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    designs.owners = {mine: "alice", theirs: "bob"}
    tee = products["Classic Tee"]

    r = add(client, "alice", tee, design_id=mine)
    assert r.status_code == 200
    line = r.json()["items"][0]
    assert line["line_id"] == f"{tee}.{mine}" and line["design_id"] == str(mine)

    # Same product, no design -> a different line.
    r = add(client, "alice", tee)
    assert len(r.json()["items"]) == 2

    r = add(client, "alice", tee, design_id=theirs)
    assert r.status_code == 404 and r.json()["code"] == "DESIGN_NOT_FOUND"
    assert len(client.get("/cart", headers=as_user("alice")).json()["items"]) == 2


def test_design_service_down_means_503_and_nothing_written(client, products, designs):
    designs.down = True
    r = add(client, "alice", products["Mug"], design_id=uuid.uuid4())
    assert r.status_code == 503 and r.json()["code"] == "DESIGN_CHECK_UNAVAILABLE"
    assert r.headers["retry-after"] == "5"
    assert client.get("/cart", headers=as_user("alice")).json()["items"] == []


def test_plain_products_do_not_call_design_service(client, products, designs):
    add(client, "alice", products["Mug"])
    assert designs.calls == 0


def test_limits(client, products):
    tee = products["Classic Tee"]
    assert add(client, "alice", tee, quantity=5).status_code == 200
    r = add(client, "alice", tee)
    assert r.status_code == 409 and r.json()["code"] == "QUANTITY_LIMIT"
    r = client.patch(f"/cart/items/{tee}", json={"quantity": 6}, headers=as_user("alice"))
    assert r.status_code == 409 and r.json()["code"] == "QUANTITY_LIMIT"
    assert client.patch(f"/cart/items/{tee}", json={"quantity": 0}, headers=as_user("alice")).status_code == 422

    add(client, "alice", products["Mug"])
    add(client, "alice", products["Hoodie"])
    r = add(client, "alice", products["Tote"])  # 4th different line, max_lines=3
    assert r.status_code == 409 and r.json()["code"] == "CART_FULL"
    # Existing lines can still grow while the cart is full.
    assert add(client, "alice", products["Mug"]).status_code == 200


def test_bad_line_ids(client, products):
    for line_id in ["nope", str(uuid.uuid4()).upper(), f"{products['Mug']}.zzz"]:
        r = client.patch(f"/cart/items/{line_id}", json={"quantity": 1}, headers=as_user("alice"))
        assert r.status_code == 404, line_id
    # PATCH never resurrects a line that is not in the cart.
    r = client.patch(f"/cart/items/{products['Mug']}", json={"quantity": 2}, headers=as_user("alice"))
    assert r.status_code == 404
    assert client.get("/cart", headers=as_user("alice")).json()["items"] == []


# -- the cart stores choices, not prices ----------------------------------------------------


def test_price_and_status_come_from_the_database_every_time(client, products, db_session):
    tee, mug = products["Classic Tee"], products["Mug"]
    add(client, "alice", tee, quantity=2)
    add(client, "alice", mug)

    set_price(db_session, tee, price_cents=1799)  # price drop after it was added
    set_price(db_session, mug, status="INACTIVE")  # taken off the shelf

    body = client.get("/cart", headers=as_user("alice")).json()
    lines = {i["line_id"]: i for i in body["items"]}
    assert lines[tee]["unit_price_cents"] == 1799 and lines[tee]["line_total_cents"] == 3598
    assert lines[mug]["available"] is False and lines[mug]["unavailable_reason"] == "PRODUCT_INACTIVE"
    assert body["subtotal_cents"] == 3598 and body["item_count"] == 2


# -- TTL ------------------------------------------------------------------------------------


def test_every_request_slides_the_ttl(client, products, store, redis_client):
    add(client, "alice", products["Mug"])
    key = store.key(user_key(ISSUER, "alice"))
    redis_client.expire(key, 10)  # pretend the cart has almost expired
    body = client.get("/cart", headers=as_user("alice")).json()
    assert body["expires_in_seconds"] == 3600
    assert 3590 <= redis_client.ttl(key) <= 3600


def test_untouched_cart_expires(redis_client, products):
    prefix = f"carttest-{uuid.uuid4().hex[:8]}:"
    short = CartStore(redis_client, prefix=prefix, ttl_seconds=1)
    try:
        owner = user_key(ISSUER, "alice")
        short.add(owner, Line(uuid.UUID(products["Mug"]), None), 1)
        assert short.read(owner).lines  # reading slides the TTL back to 1 s
        time.sleep(1.5)
        assert short.read(owner).lines == {}
    finally:
        for k in redis_client.scan_iter(f"{prefix}*"):
            redis_client.delete(k)
