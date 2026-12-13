"""Session 16: checkout, Stripe webhook, outbox, SQS workers and reconciliation.

Runs without external services: SQLite in memory, a fake cart, the simulated payment
provider, MemoryQueue (SQS semantics: visibility timeout, redrive to DLQ, duplicates)
and the mock print-on-demand provider.
"""

import json
import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import Identity, bearer_token, current_identity
from app.cart.designs import NOT_FOUND, OWNED, get_design_checker
from app.cart.store import Line, Snapshot, get_cart_store, user_key
from app.db import Base, get_db
from app.main import app
from app.models import Product
from app.orders.models import MockPodOrder, NotificationSent, Order, OutboxEvent
from app.orders.payments import SignatureError, SimulatedCheckout, sign_payload, verify_signature
from app.orders.providers import LogEmail, MockPod, TransientPodError
from app.orders.queues import MemoryQueue
from app.orders.router import get_payment_provider, get_webhook_secret
from app.orders.service import fulfill, handle_event, notify, publish_outbox, reconcile, run_worker_once

ISSUER = "https://issuer.test"
SECRET = "whsec_test_secret"


class FakeCart:
    def __init__(self):
        self.carts: dict[str, dict[str, int]] = {}
        self.cleared: list[str] = []

    def put(self, user: str, product_id, qty: int, design_id=None):
        self.carts.setdefault(user_key(ISSUER, user), {})[Line(product_id, design_id).line_id] = qty

    def read(self, owner):
        return Snapshot(lines=dict(self.carts.get(owner, {})), ttl_seconds=3600)

    def clear(self, owner):
        self.cleared.append(owner)
        self.carts.pop(owner, None)


class FakeDesigns:
    def __init__(self):
        self.owners: dict[uuid.UUID, str] = {}

    def check(self, design_id, token):
        return OWNED if self.owners.get(design_id) == token else NOT_FOUND


@pytest.fixture()
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=True)


@pytest.fixture()
def db(session_factory):
    s = session_factory()
    yield s
    s.close()


@pytest.fixture()
def products(db):
    tee = Product(name="Classic Tee", price_cents=2500, status="ACTIVE")
    mug = Product(name="Ceramic Mug", price_cents=1800, status="ACTIVE")
    old = Product(name="Old Cap", price_cents=900, status="INACTIVE")
    db.add_all([tee, mug, old])
    db.commit()
    return {"tee": tee.id, "mug": mug.id, "old": old.id}


@pytest.fixture()
def client(session_factory, products):
    cart, designs = FakeCart(), FakeDesigns()

    def override_db():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    def fake_identity(request: Request) -> Identity:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return Identity(issuer=ISSUER, sub=token, username=token)

    def fake_token(request: Request) -> str:
        return request.headers.get("Authorization", "").removeprefix("Bearer ").strip()

    app.dependency_overrides.update({
        get_db: override_db,
        current_identity: fake_identity,
        bearer_token: fake_token,
        get_cart_store: lambda: cart,
        get_design_checker: lambda: designs,
        get_payment_provider: lambda: SimulatedCheckout("https://shop.test"),
        get_webhook_secret: lambda: SECRET,
    })
    c = TestClient(app)  # no context manager: skips the startup create_all against DATABASE_URL
    c.cart, c.designs, c.products = cart, designs, products
    yield c
    app.dependency_overrides.clear()


def _event(order_id, event_type="checkout.session.completed", event_id=None, payment_status="paid"):
    return {"id": event_id or f"evt_{uuid.uuid4().hex[:12]}", "type": event_type,
            "data": {"object": {"id": "cs_test", "payment_status": payment_status, "metadata": {"order_id": str(order_id)}}}}


def _post_webhook(client, event, secret=SECRET, timestamp=None):
    body = json.dumps(event).encode()
    return client.post("/stripe/webhook", content=body,
                       headers={"Stripe-Signature": sign_payload(body, secret, timestamp), "Content-Type": "application/json"})


# -- signatures ---------------------------------------------------------------------------

def test_signature_accepts_valid_and_rejects_tampering():
    body = json.dumps({"id": "evt_1", "type": "x"}).encode()
    header = sign_payload(body, SECRET)
    assert verify_signature(body, header, SECRET)["id"] == "evt_1"
    with pytest.raises(SignatureError):
        verify_signature(body + b" ", header, SECRET)
    with pytest.raises(SignatureError):
        verify_signature(body, header, "whsec_other")
    with pytest.raises(SignatureError):
        verify_signature(body, sign_payload(body, SECRET, timestamp=1_000), SECRET)  # replay of an old event
    with pytest.raises(SignatureError):
        verify_signature(body, None, SECRET)
    with pytest.raises(SignatureError):
        verify_signature(body, header, "")  # no secret configured: never skip verification


def test_webhook_endpoint_rejects_bad_signature_and_missing_secret(client):
    assert _post_webhook(client, _event(uuid.uuid4()), secret="wrong").status_code == 400
    app.dependency_overrides[get_webhook_secret] = lambda: ""
    assert _post_webhook(client, _event(uuid.uuid4())).status_code == 503


# -- checkout -----------------------------------------------------------------------------

def _checkout(client, user="alice", key="key-0000001"):
    return client.post("/checkout", json={}, headers={"Authorization": f"Bearer {user}", "Idempotency-Key": key})


def test_checkout_prices_from_database_and_is_idempotent(client):
    client.cart.put("alice", client.products["tee"], 2)
    client.cart.put("alice", client.products["mug"], 1)
    first = _checkout(client)
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["status"] == "PENDING" and body["amount_cents"] == 2 * 2500 + 1800
    assert body["simulated_payment"] is True and body["checkout_url"].startswith("https://shop.test/simulated-checkout")
    again = _checkout(client)  # double click / network retry
    assert again.json()["order_id"] == body["order_id"]
    assert len(client.get("/orders", headers={"Authorization": "Bearer alice"}).json()) == 1


def test_checkout_requires_key_and_rejects_bad_carts(client):
    assert client.post("/checkout", json={}, headers={"Authorization": "Bearer alice"}).status_code == 400
    assert _checkout(client, key="key-empty-1").json()["code"] == "CART_EMPTY"
    client.cart.put("bob", client.products["old"], 1)
    assert _checkout(client, user="bob").json()["code"] == "ITEM_UNAVAILABLE"
    client.cart.put("carol", client.products["tee"], 1, design_id=uuid.uuid4())  # not carol's design
    assert _checkout(client, user="carol").json()["code"] == "DESIGN_NOT_FOUND"


def test_checkout_off_when_orders_disabled(client, monkeypatch):
    monkeypatch.setenv("ORDERS_ENABLED", "false")
    client.cart.put("alice", client.products["tee"], 1)
    r = _checkout(client)
    assert r.status_code == 503 and r.json()["code"] == "ORDERS_DISABLED"


def test_orders_are_private(client):
    client.cart.put("alice", client.products["tee"], 1)
    order_id = _checkout(client).json()["order_id"]
    assert client.get(f"/orders/{order_id}", headers={"Authorization": "Bearer alice"}).status_code == 200
    assert client.get(f"/orders/{order_id}", headers={"Authorization": "Bearer mallory"}).status_code == 404


# -- webhook ------------------------------------------------------------------------------

def test_paid_webhook_is_idempotent_in_three_layers(client, session_factory):
    client.cart.put("alice", client.products["tee"], 1)
    order_id = _checkout(client).json()["order_id"]
    event = _event(order_id)
    assert _post_webhook(client, event).json()["outcome"] == "paid"
    assert _post_webhook(client, event).json()["outcome"] == "duplicate_event"          # layer 1: event id
    other = _event(order_id, "checkout.session.async_payment_succeeded")
    assert _post_webhook(client, other).json()["outcome"] == "already_handled"          # layer 2: state machine
    with session_factory() as s:                                                          # layer 3: one transaction
        assert s.get(Order, uuid.UUID(order_id)).status == "PAID"
        assert s.scalar(select(func.count()).select_from(OutboxEvent)) == 1
    assert user_key(ISSUER, "alice") in client.cart.cleared  # cart emptied only after payment


def test_unpaid_and_expired_sessions(client, session_factory):
    client.cart.put("alice", client.products["tee"], 1)
    order_id = _checkout(client).json()["order_id"]
    assert _post_webhook(client, _event(order_id, payment_status="unpaid")).json()["outcome"] == "awaiting_async_payment"
    assert _post_webhook(client, _event(order_id, "checkout.session.expired")).json()["outcome"] == "expired"
    assert _post_webhook(client, _event(order_id)).json()["outcome"] == "already_handled"  # too late: stays EXPIRED
    with session_factory() as s:
        assert s.get(Order, uuid.UUID(order_id)).status == "EXPIRED"


# -- outbox, workers, reconciliation --------------------------------------------------------

def _paid_order(db, products, owner="o1"):
    from app.orders.service import CartLine, create_order
    order, _ = create_order(db, owner, f"k-{uuid.uuid4().hex[:10]}", [CartLine(products["tee"], None, 1)])
    assert handle_event(db, _event(order.id)) == "paid"
    return order.id


def test_publisher_marks_only_accepted_messages(db, products):
    _paid_order(db, products)
    queue = MemoryQueue()
    assert publish_outbox(db, {"payment-success": queue}) == 1
    assert publish_outbox(db, {"payment-success": queue}) == 0
    assert queue.backlog() == 1

    class Down:
        def send_batch(self, bodies):
            raise ConnectionError("sqs down")

    _paid_order(db, products, owner="o2")
    assert publish_outbox(db, {"payment-success": Down()}) == 0
    assert db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.published_at.is_(None))) == 1


def test_fulfill_survives_crash_after_provider_accepted(session_factory, db, products):
    order_id = _paid_order(db, products)
    pod = MockPod()
    queue = MemoryQueue(visibility_timeout=0)  # redeliver immediately
    publish_outbox(db, {"payment-success": queue})
    crash = iter([True, False])
    handler = lambda s, body: fulfill(s, pod, body, sleep=lambda _: None, crash_after_submit=lambda: next(crash))  # noqa: E731
    assert run_worker_once(session_factory, queue, handler) == {"failed": 1}
    assert run_worker_once(session_factory, queue, handler) == {"sent": 1}
    with session_factory() as s:
        assert s.get(Order, order_id).status == "SENT_TO_POD"
        assert s.scalar(select(func.count()).select_from(MockPodOrder)) == 1   # no duplicate print order
    assert pod.created == 1 and pod.deduplicated == 1


def test_fulfill_retries_transient_errors_then_dead_letters_permanent_ones(session_factory, db, products):
    order_id = _paid_order(db, products)
    sleeps = []
    flaky = MockPod(transient_failure_rate=1.0)
    with pytest.raises(TransientPodError):
        fulfill(db, flaky, {"order_id": str(order_id)}, sleep=sleeps.append)
    assert sleeps == [1.0, 2.0, 4.0]  # backoff before giving the message back to SQS

    rejecting = MockPod(permanent_orders=lambda _id: True)
    queue = MemoryQueue(visibility_timeout=0, max_receives=3)
    publish_outbox(db, {"payment-success": queue})
    handler = lambda s, body: fulfill(s, rejecting, body, sleep=lambda _: None)  # noqa: E731
    for _ in range(4):
        run_worker_once(session_factory, queue, handler)
    assert len(queue.dead_letters) == 1 and queue.empty()


def test_timeout_after_provider_accepted_is_retried_without_a_second_print_order(db, products):
    other = _paid_order(db, products, owner="o-amb")
    flaky_then_ok = MockPod(ambiguous_timeout_rate=1.0)
    sleeps = []
    original = flaky_then_ok.submit

    def submit(session, order, idempotency_key):
        try:
            return original(session, order, idempotency_key)
        finally:
            flaky_then_ok.ambiguous_timeout_rate = 0.0  # only the first response is lost

    flaky_then_ok.submit = submit
    assert fulfill(db, flaky_then_ok, {"order_id": str(other)}, sleep=sleeps.append) == "sent"
    assert sleeps == [1.0] and flaky_then_ok.created == 1 and flaky_then_ok.deduplicated == 1
    assert db.scalar(select(func.count()).select_from(MockPodOrder).where(MockPodOrder.order_id == other)) == 1


def test_notification_sent_once(session_factory, db, products):
    order_id = _paid_order(db, products)
    email = LogEmail()
    body = {"order_id": str(order_id), "kind": "order_sent"}
    assert notify(db, email, body) == "sent"
    assert notify(db, email, body) == "duplicate"
    assert email.sent == [(str(order_id), "order_sent")]

    class Broken:
        def send(self, order, kind):
            raise ConnectionError("ses down")

    body2 = {"order_id": str(order_id), "kind": "shipped"}
    with pytest.raises(ConnectionError):
        notify(db, Broken(), body2)
    db.rollback()
    assert db.get(NotificationSent, (order_id, "shipped")) is None  # will be retried


def test_reconcile_requeues_stuck_paid_orders_and_applies_missed_payments(db, products):
    _paid_order(db, products)
    publish_outbox(db, {"payment-success": MemoryQueue()})  # the message is then "lost"
    later = datetime.now(timezone.utc) + timedelta(minutes=11)
    assert reconcile(db, SimulatedCheckout())["requeued"] == 0  # too early: not stuck yet
    counts = reconcile(db, SimulatedCheckout(), now=later)
    assert counts["requeued"] == 1
    for _ in range(3):  # each re-announcement is "lost" again
        publish_outbox(db, {"payment-success": MemoryQueue()})
        counts = reconcile(db, SimulatedCheckout(), now=later)
    assert counts == {"paid": 0, "expired": 0, "requeued": 0, "needs_attention": 1}  # capped, not looping

    from app.orders.service import CartLine, create_order
    pending, _ = create_order(db, "o9", "k-pending-1", [CartLine(products["mug"], None, 1)])
    pending.payment_session_id = "cs_live_missed"
    db.commit()

    class Stripe:
        def get_session(self, sid):
            return {"id": sid, "payment_status": "paid", "status": "complete"}

    counts = reconcile(db, Stripe(), now=datetime.now(timezone.utc) + timedelta(minutes=31))
    assert counts["paid"] == 1 and db.get(Order, pending.id).status == "PAID"


def test_pipeline_end_to_end_with_duplicates_and_failures(session_factory, db, products):
    """300 paid orders through publisher -> payment-success -> fulfillment -> notification,
    with duplicate deliveries, 20% transient provider failures and a few permanent ones."""
    rng = random.Random(3)
    ids = [_paid_order(db, products, owner=f"u{i}") for i in range(300)]
    permanent = set(rng.sample(ids, 3))
    pod = MockPod(transient_failure_rate=0.2, rng=rng, permanent_orders=lambda oid: oid in permanent)
    pay_q = MemoryQueue(visibility_timeout=0, duplicate_rate=0.05, rng=rng)
    note_q = MemoryQueue(visibility_timeout=0, duplicate_rate=0.05, rng=rng)
    queues = {"payment-success": pay_q, "notification": note_q}
    email = LogEmail()
    for _ in range(200):
        with session_factory() as s:
            publish_outbox(s, queues)
        run_worker_once(session_factory, pay_q, lambda s, b: fulfill(s, pod, b, sleep=lambda _: None))
        run_worker_once(session_factory, note_q, lambda s, b: notify(s, email, b))
        if pay_q.empty() and note_q.empty():
            with session_factory() as s:
                if not s.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.published_at.is_(None))):
                    break
    with session_factory() as s:
        sent = s.scalar(select(func.count()).select_from(Order).where(Order.status == "SENT_TO_POD"))
        print_orders = s.scalar(select(func.count()).select_from(MockPodOrder))
    assert sent == 297 and print_orders == 297          # every order except the rejected ones, each printed once
    assert len(pay_q.dead_letters) == 3                   # the rejected ones are parked for a human
    assert len(email.sent) == len(set(email.sent)) == 297  # one e-mail per order despite duplicates
