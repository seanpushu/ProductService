"""Order pipeline under real concurrency on PostgreSQL.

The SQLite tests check the logic one call at a time.  These start several threads with
their own connections at the same moment (a barrier), the way Stripe retries and SQS
duplicate deliveries arrive in production, and check that row locks, unique keys and
conditional updates still give exactly one result.

Run with TEST_DATABASE_URL (see conftest.py).  Only rows tagged with this run are removed.
"""

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")

RUN = f"pgord-{uuid.uuid4().hex[:8]}"
THREADS = 8


@pytest.fixture(scope="module")
def factory():
    from app.db import Base
    from app.models import Product
    from app.orders.models import MockPodOrder, NotificationSent, Order, OrderItem, OutboxEvent, ProcessedEvent

    engine = create_engine(os.environ["TEST_DATABASE_URL"], pool_size=THREADS + 2, max_overflow=0)
    assert engine.dialect.name == "postgresql"
    Base.metadata.create_all(engine)
    make = sessionmaker(bind=engine, expire_on_commit=False)
    yield make
    with make() as s:
        ids = select(Order.id).where(Order.owner.like(f"{RUN}%"))
        for model, column in ((OutboxEvent, OutboxEvent.order_id), (NotificationSent, NotificationSent.order_id),
                              (MockPodOrder, MockPodOrder.order_id), (OrderItem, OrderItem.order_id)):
            s.execute(delete(model).where(column.in_(ids)))
        s.execute(delete(Order).where(Order.owner.like(f"{RUN}%")))
        s.execute(delete(ProcessedEvent).where(ProcessedEvent.event_id.like(f"{RUN}%")))
        s.execute(delete(Product).where(Product.name.like(f"{RUN}%")))
        s.commit()
    engine.dispose()


@pytest.fixture(scope="module")
def product_id(factory):
    from app.models import Product

    with factory() as s:
        p = Product(name=f"{RUN} tee", price_cents=2500, status="ACTIVE")
        s.add(p)
        s.commit()
        return p.id


def _order(factory, product_id, paid=False):
    from app.orders.service import CartLine, create_order, handle_event

    with factory() as s:
        order, _ = create_order(s, f"{RUN}-{uuid.uuid4().hex[:8]}", uuid.uuid4().hex, [CartLine(product_id, None, 1)])
        if paid:
            assert handle_event(s, _event(order.id)) == "paid"
        return order.id


def _event(order_id, event_type="checkout.session.completed", event_id=None):
    return {"id": event_id or f"{RUN}-evt-{uuid.uuid4().hex[:10]}", "type": event_type,
            "data": {"object": {"payment_status": "paid", "metadata": {"order_id": str(order_id)}}}}


def _at_once(fn, n=THREADS):
    """Run fn(i) in n threads released together; return the results."""
    barrier = threading.Barrier(n)

    def run(i):
        barrier.wait()
        return fn(i)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(run, range(n)))


def _outbox_rows(factory, order_id, topic):
    from app.orders.models import OutboxEvent

    with factory() as s:
        return s.scalar(select(func.count()).select_from(OutboxEvent)
                        .where(OutboxEvent.order_id == order_id, OutboxEvent.topic == topic))


def test_same_event_delivered_concurrently_is_applied_once(factory, product_id):
    from app.orders.models import Order
    from app.orders.service import handle_event

    order_id = _order(factory, product_id)
    event = _event(order_id)

    def deliver(_):
        with factory() as s:
            return handle_event(s, event)

    outcomes = _at_once(deliver)
    assert sorted(outcomes) == ["duplicate_event"] * (THREADS - 1) + ["paid"]
    assert _outbox_rows(factory, order_id, "payment-success") == 1
    with factory() as s:
        assert s.get(Order, order_id).status == "PAID"


def test_different_paid_events_for_one_order_move_it_once(factory, product_id):
    from app.orders.service import handle_event

    order_id = _order(factory, product_id)
    kinds = ["checkout.session.completed", "checkout.session.async_payment_succeeded"]

    def deliver(i):
        with factory() as s:
            return handle_event(s, _event(order_id, kinds[i % 2]))

    outcomes = _at_once(deliver)
    assert outcomes.count("paid") == 1 and outcomes.count("already_handled") == THREADS - 1
    assert _outbox_rows(factory, order_id, "payment-success") == 1


def test_paid_and_expired_racing_end_in_one_state(factory, product_id):
    from app.orders.models import Order
    from app.orders.service import handle_event

    order_id = _order(factory, product_id)
    kinds = ["checkout.session.completed", "checkout.session.expired"]

    def deliver(i):
        with factory() as s:
            return handle_event(s, _event(order_id, kinds[i % 2]))

    outcomes = _at_once(deliver)
    assert outcomes.count("paid") + outcomes.count("expired") == 1
    with factory() as s:
        status = s.get(Order, order_id).status
    assert status in {"PAID", "EXPIRED"}
    assert _outbox_rows(factory, order_id, "payment-success") == (1 if status == "PAID" else 0)


def test_parallel_publishers_send_each_outbox_row_once(factory, product_id):
    from app.orders.queues import MemoryQueue
    from app.orders.service import publish_outbox

    with factory() as s:  # start from an empty outbox
        while publish_outbox(s, {"payment-success": MemoryQueue(), "notification": MemoryQueue()}):
            pass
    ids = {str(_order(factory, product_id, paid=True)) for _ in range(60)}
    queue = MemoryQueue()
    sent: list[str] = []
    lock = threading.Lock()
    original = queue.send_batch

    def recording_send(bodies):
        with lock:
            sent.extend(b["order_id"] for b in bodies)
        return original(bodies)

    queue.send_batch = recording_send

    def publisher(_):
        total = 0
        with factory() as s:
            while (n := publish_outbox(s, {"payment-success": queue}, batch=5)) > 0:
                total += n
        return total

    totals = _at_once(publisher, 4)
    assert sum(totals) == len(sent) == 60          # no row sent twice ...
    assert set(sent) == ids                         # ... and none skipped
    assert sum(1 for t in totals if t) > 1          # the work really was shared (SKIP LOCKED)


def test_duplicate_payment_messages_create_one_print_order(factory, product_id):
    from app.orders.models import MockPodOrder, Order
    from app.orders.providers import MockPod
    from app.orders.service import fulfill

    order_id = _order(factory, product_id, paid=True)
    pod = MockPod()

    def consume(_):
        with factory() as s:
            return fulfill(s, pod, {"order_id": str(order_id)}, sleep=lambda _: None)

    outcomes = _at_once(consume)
    assert outcomes.count("sent") == 1 and outcomes.count("duplicate") == THREADS - 1
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(MockPodOrder).where(MockPodOrder.order_id == order_id)) == 1
        assert s.get(Order, order_id).status == "SENT_TO_POD"
    assert _outbox_rows(factory, order_id, "notification") == 1


def test_database_rejects_unknown_status(factory, product_id):
    order_id = _order(factory, product_id)
    with factory() as s, pytest.raises(IntegrityError):
        s.execute(text("UPDATE orders SET status = 'SHIPPED_TWICE' WHERE id = :id"), {"id": order_id})
        s.commit()
