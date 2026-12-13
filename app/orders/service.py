"""Order pipeline logic, kept free of HTTP and AWS details so tests and the load simulation
call exactly the code that production runs.

    checkout  : cart -> PENDING order (short transaction) -> payment session (outside it)
    webhook   : verified event -> dedupe -> PENDING->PAID + outbox row (one transaction)
    publisher : outbox rows -> SQS (payment-success / notification)
    fulfill   : payment-success message -> POD (idempotency key = order id) -> PAID->SENT_TO_POD + outbox
    notify    : notification message -> one e-mail per (order, kind)
    reconcile : repair what a lost webhook or lost message left behind
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Product
from app.orders.models import (
    TOPIC_NOTIFICATION,
    TOPIC_PAYMENT_SUCCESS,
    NotificationSent,
    Order,
    OrderItem,
    OutboxEvent,
    ProcessedEvent,
)
from app.orders.payments import LineForPayment, PaymentUnavailable
from app.orders.providers import PermanentPodError, TransientPodError

log = logging.getLogger("productservice.orders")
if not log.handlers:  # JSON lines on stdout -> CloudWatch Logs
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _emit(event: str, **fields: object) -> None:
    log.info(json.dumps({"event": event, **fields}, default=str))


class OrderError(Exception):
    def __init__(self, status_code: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers or {}


@dataclass(frozen=True)
class CartLine:
    product_id: uuid.UUID
    design_id: uuid.UUID | None
    quantity: int


# -- checkout ------------------------------------------------------------------------------


def create_order(db: Session, owner: str, idempotency_key: str, lines: list[CartLine]) -> tuple[Order, bool]:
    """Price the cart from the database and store a PENDING order.  Returns (order, created).

    The same (owner, idempotency_key) always returns the same order, so a double click or
    a network retry cannot create two orders.
    """
    existing = db.scalar(select(Order).where(Order.owner == owner, Order.idempotency_key == idempotency_key))
    if existing is not None:
        return existing, False
    if not lines:
        raise OrderError(400, "CART_EMPTY", "Your cart is empty.")
    ids = {line.product_id for line in lines}
    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))}
    currency = None
    for line in lines:
        product = products.get(line.product_id)
        if product is None or product.status != "ACTIVE":
            raise OrderError(409, "ITEM_UNAVAILABLE", "An item in your cart is no longer on sale. Remove it and try again.")
        if currency is None:
            currency = product.currency
        elif product.currency != currency:
            raise OrderError(409, "CURRENCY_MISMATCH", "Items in different currencies cannot be paid together.")
    order = Order(owner=owner, idempotency_key=idempotency_key, status="PENDING", currency=currency or "USD", amount_cents=0)
    total = 0
    for line in lines:
        product = products[line.product_id]
        total += product.price_cents * line.quantity
        order.items.append(OrderItem(
            product_id=product.id, design_id=line.design_id, name=product.name,
            unit_price_cents=product.price_cents, quantity=line.quantity,
        ))
    order.amount_cents = total
    db.add(order)
    try:
        db.commit()
    except IntegrityError:  # the same key won a race with us
        db.rollback()
        existing = db.scalar(select(Order).where(Order.owner == owner, Order.idempotency_key == idempotency_key))
        if existing is None:
            raise
        return existing, False
    _emit("order_created", order=order.id, amount_cents=total, lines=len(lines))
    return order, True


def attach_payment_session(db: Session, order: Order, provider, *, success_url: str, cancel_url: str) -> Order:
    """Create the payment session outside the order transaction (a slow external call must
    not hold database locks).  Safe to call again: Stripe dedupes on the idempotency key."""
    if order.payment_session_id:
        return order
    try:
        session = provider.create_session(
            order_id=order.id,
            currency=order.currency,
            lines=[LineForPayment(i.name, i.unit_price_cents, i.quantity) for i in order.items],
            success_url=success_url,
            cancel_url=cancel_url,
            idempotency_key=f"checkout-{order.id}",
        )
    except PaymentUnavailable as exc:
        _emit("payment_session_failed", order=order.id, error=str(exc)[:200])
        raise OrderError(502, "PAYMENT_UNAVAILABLE", "Payment could not be started. Please try again.", {"Retry-After": "5"}) from exc
    order.payment_session_id = session.id
    order.checkout_url = session.url
    order.simulated_payment = session.simulated
    db.commit()
    return order


# -- webhook -------------------------------------------------------------------------------

PAID_EVENTS = {"checkout.session.completed", "checkout.session.async_payment_succeeded"}


def _transition(db: Session, order_id: uuid.UUID, from_status: str, to_status: str, **values) -> bool:
    result = db.execute(
        update(Order)
        .where(Order.id == order_id, Order.status == from_status)
        .values(status=to_status, **values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def handle_event(db: Session, event: dict) -> str:
    """Apply one verified Stripe event.  Idempotent in three layers: the event id is
    recorded, the state change is conditional, and both happen in one transaction with
    the outbox row.  Returns a short outcome for logs and tests."""
    event_id, event_type = str(event["id"]), str(event["type"])
    db.add(ProcessedEvent(event_id=event_id, kind="stripe"))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        _emit("webhook", stripe_event=event_id, type=event_type, outcome="duplicate_event")
        return "duplicate_event"

    obj = (event.get("data") or {}).get("object") or {}
    order_id_raw = (obj.get("metadata") or {}).get("order_id") or obj.get("client_reference_id")
    outcome = "ignored_type"
    order_id = None
    if order_id_raw:
        try:
            order_id = uuid.UUID(str(order_id_raw))
        except ValueError:
            outcome = "bad_order_id"
    if order_id is not None:
        if event_type in PAID_EVENTS:
            if event_type == "checkout.session.completed" and obj.get("payment_status") != "paid":
                outcome = "awaiting_async_payment"  # e.g. bank transfer: wait for async_payment_succeeded
            elif _transition(db, order_id, "PENDING", "PAID", paid_at=_now()):
                db.add(OutboxEvent(topic=TOPIC_PAYMENT_SUCCESS, order_id=order_id, payload={"reason": event_type}))
                outcome = "paid"
            else:
                outcome = "already_handled"  # a different event already moved this order
        elif event_type == "checkout.session.expired":
            outcome = "expired" if _transition(db, order_id, "PENDING", "EXPIRED") else "already_handled"
        elif event_type == "checkout.session.async_payment_failed":
            outcome = "payment_failed" if _transition(db, order_id, "PENDING", "PAYMENT_FAILED") else "already_handled"
    db.commit()
    _emit("webhook", stripe_event=event_id, type=event_type, order=order_id, outcome=outcome)
    return outcome


# -- outbox publisher ----------------------------------------------------------------------


def publish_outbox(db: Session, queues: dict, *, batch: int = 100, dialect: str | None = None) -> int:
    """Ship unpublished outbox rows.  Several publishers can run: on PostgreSQL rows are
    claimed with FOR UPDATE SKIP LOCKED.  A crash after sending but before marking
    re-sends those rows later, which the consumers' idempotency absorbs."""
    query = select(OutboxEvent).where(OutboxEvent.published_at.is_(None)).order_by(OutboxEvent.id).limit(batch)
    if (dialect or db.get_bind().dialect.name) == "postgresql":
        query = query.with_for_update(skip_locked=True)
    rows = list(db.scalars(query))
    published = 0
    by_topic: dict[str, list[OutboxEvent]] = {}
    for row in rows:
        by_topic.setdefault(row.topic, []).append(row)
    now = _now()
    for topic, items in by_topic.items():
        queue = queues.get(topic)
        if queue is None:
            continue
        for start in range(0, len(items), 10):
            chunk = items[start:start + 10]
            bodies = [{"event_id": f"outbox-{r.id}", "topic": r.topic, "order_id": str(r.order_id), **(r.payload or {})} for r in chunk]
            try:
                accepted = queue.send_batch(bodies)
            except Exception as exc:  # noqa: BLE001 - keep the rest of the batch moving
                _emit("outbox_send_failed", topic=topic, error=str(exc)[:200])
                accepted = 0
            for r in chunk[:accepted]:
                r.published_at = now
                published += 1
            for r in chunk[accepted:]:
                r.attempts += 1
    db.commit()
    return published


# -- workers -------------------------------------------------------------------------------


def fulfill(db: Session, pod, body: dict, *, sleep: Callable[[float], None] = time.sleep,
            backoff: tuple[float, ...] = (1.0, 2.0, 4.0), crash_after_submit: Callable[[], bool] | None = None) -> str:
    """Handle one payment-success message.  Raises on failure so the message is NOT deleted
    and SQS redelivers it (after 3 receives it goes to the dead-letter queue)."""
    order_id = uuid.UUID(body["order_id"])
    order = db.get(Order, order_id)
    if order is None:
        return "missing_order"
    if order.status == "SENT_TO_POD":
        return "duplicate"  # already done: a redelivery or a duplicate message
    if order.status != "PAID":
        return "skipped_state"
    attempts = 0
    while True:
        try:
            pod_order_id = pod.submit(db, order, idempotency_key=f"order-{order.id}")
            break
        except TransientPodError:
            if attempts >= len(backoff):
                raise
            sleep(backoff[attempts])
            attempts += 1
    if crash_after_submit is not None and crash_after_submit():
        # Fault injection for the load test: the provider accepted the order but this
        # worker dies before recording it.  The message stays in the queue.
        raise RuntimeError("worker crashed after POD accepted the order")
    if _transition(db, order_id, "PAID", "SENT_TO_POD", pod_order_id=pod_order_id, sent_to_pod_at=_now()):
        db.add(OutboxEvent(topic=TOPIC_NOTIFICATION, order_id=order_id, payload={"kind": "order_sent"}))
        db.commit()
        _emit("fulfilled", order=order_id, pod_order=pod_order_id, pod_retries=attempts)
        return "sent"
    db.rollback()
    return "duplicate"


def notify(db: Session, email, body: dict) -> str:
    order_id = uuid.UUID(body["order_id"])
    kind = str(body.get("kind", "order_update"))
    order = db.get(Order, order_id)
    if order is None:
        return "missing_order"
    db.add(NotificationSent(order_id=order_id, kind=kind))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return "duplicate"
    email.send(order, kind)  # if this raises, the row is rolled back and the message retried
    db.commit()
    return "sent"


def run_worker_once(db_factory, queue, handler: Callable[[Session, dict], str], *, max_messages: int = 10) -> dict[str, int]:
    """Receive one batch and handle each message.  Delete only after success."""
    counts: dict[str, int] = {}
    for message in queue.receive(max_messages):
        db = db_factory()
        try:
            outcome = handler(db, message.body)
            queue.delete(message.receipt)
        except PermanentPodError as exc:
            db.rollback()
            outcome = "permanent_failure"
            _emit("worker_failed", message=message.message_id, receives=message.receive_count, error=str(exc)[:200])
        except Exception as exc:  # noqa: BLE001 - leave the message for redelivery
            db.rollback()
            outcome = "failed"
            _emit("worker_failed", message=message.message_id, receives=message.receive_count, error=str(exc)[:200])
        finally:
            db.close()
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


# -- reconciliation ------------------------------------------------------------------------


MAX_ANNOUNCEMENTS = 3  # payment-success messages per order before a human has to look


def reconcile(db: Session, provider, *, now: datetime | None = None,
              pending_after: timedelta = timedelta(minutes=30), paid_after: timedelta = timedelta(minutes=10)) -> dict[str, int]:
    """Repair state that a lost webhook or a lost message left behind."""
    now = now or _now()
    counts = {"paid": 0, "expired": 0, "requeued": 0, "needs_attention": 0}
    # 1. PENDING too long: ask Stripe (the source of truth for payments).
    stale = db.scalars(select(Order).where(
        Order.status == "PENDING", Order.payment_session_id.is_not(None), Order.created_at < now - pending_after))
    for order in list(stale):
        session = provider.get_session(order.payment_session_id)
        if not session:
            continue
        if session.get("payment_status") == "paid":
            event = {"id": f"reconcile-{order.payment_session_id}", "type": "checkout.session.completed",
                     "data": {"object": {**session, "metadata": {"order_id": str(order.id)}}}}
            if handle_event(db, event) == "paid":
                counts["paid"] += 1
        elif session.get("status") == "expired":
            event = {"id": f"reconcile-exp-{order.payment_session_id}", "type": "checkout.session.expired",
                     "data": {"object": {"metadata": {"order_id": str(order.id)}}}}
            if handle_event(db, event) == "expired":
                counts["expired"] += 1
    # 2. PAID too long without reaching the provider, and nothing left in the outbox: re-announce,
    #    at most MAX_ANNOUNCEMENTS times in total.  An order the provider keeps rejecting would
    #    otherwise cycle through the dead-letter queue forever; it is reported instead.
    pending_ids = select(OutboxEvent.order_id).where(OutboxEvent.published_at.is_(None))
    announced = (select(func.count()).select_from(OutboxEvent)
                 .where(OutboxEvent.order_id == Order.id, OutboxEvent.topic == TOPIC_PAYMENT_SUCCESS)
                 .scalar_subquery())
    stuck = db.scalars(select(Order).where(
        Order.status == "PAID", Order.paid_at < now - paid_after, Order.id.not_in(pending_ids)))
    for order in list(stuck):
        if db.scalar(select(announced).where(Order.id == order.id)) >= MAX_ANNOUNCEMENTS:
            counts["needs_attention"] += 1
            continue
        db.add(OutboxEvent(topic=TOPIC_PAYMENT_SUCCESS, order_id=order.id, payload={"reason": "reconcile"}))
        counts["requeued"] += 1
    db.commit()
    if any(counts.values()):
        _emit("reconcile", **counts)
    return counts


def order_counts(db: Session) -> dict[str, int]:
    return dict(db.execute(select(Order.status, func.count()).group_by(Order.status)).all())
