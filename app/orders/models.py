"""Tables for orders, payments and the asynchronous fulfillment pipeline (Session 16).

Order state machine (only these transitions, each guarded by `WHERE status = <from>`):

    PENDING --checkout.session.completed (paid)--> PAID --POD accepted--> SENT_TO_POD
    PENDING --checkout.session.expired-----------> EXPIRED
    PENDING --checkout.session.async_payment_failed--> PAYMENT_FAILED

Stripe is the source of truth for payment state; this database is the source of truth
for order state.  An order only becomes PAID through a signature-verified webhook (or the
reconciliation job asking Stripe directly), never because the browser reached success_url.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

ORDER_STATUSES = ("PENDING", "PAID", "SENT_TO_POD", "EXPIRED", "PAYMENT_FAILED")

TOPIC_PAYMENT_SUCCESS = "payment-success"
TOPIC_NOTIFICATION = "notification"


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("owner", "idempotency_key", name="uq_orders_owner_idempotency_key"),
        CheckConstraint("amount_cents >= 0", name="ck_orders_amount_non_negative"),
        CheckConstraint(
            "status IN ('PENDING', 'PAID', 'SENT_TO_POD', 'EXPIRED', 'PAYMENT_FAILED')",
            name="ck_orders_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # Same opaque key the cart uses: sha256(issuer|sub)[:32].  No e-mail or name is stored.
    owner: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING", index=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="USD")
    payment_session_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    checkout_url: Mapped[str | None] = mapped_column(String(2048))
    simulated_payment: Mapped[bool] = mapped_column(default=False, nullable=False)
    pod_order_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_to_pod_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderItem.id"
    )


class OrderItem(Base):
    """A line frozen at checkout time: later price or name changes do not touch it."""

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_items_quantity_positive"),
        CheckConstraint("unit_price_cents >= 0", name="ck_order_items_price_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    design_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    unit_price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)

    order: Mapped[Order] = relationship(back_populates="items")


class ProcessedEvent(Base):
    """Idempotency record: an event id that has already been handled.

    `kind` separates namespaces: "stripe" for webhook event ids, "reconcile" for
    corrections made by the reconciliation job.
    """

    __tablename__ = "processed_events"

    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OutboxEvent(Base):
    """Transactional outbox: written in the same transaction as the state change it
    announces, then shipped to SQS by the publisher.  So there is never a PAID order
    without a payment-success message, or a message for an order that was rolled back.
    """

    __tablename__ = "outbox_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    topic: Mapped[str] = mapped_column(String(40), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class NotificationSent(Base):
    """One row per (order, kind): a redelivered message cannot send the same e-mail twice."""

    __tablename__ = "notifications_sent"

    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MockPodOrder(Base):
    """State of the *mock* print-on-demand provider (POD_MODE=mock).

    A real provider keeps this on its side and dedupes requests by Idempotency-Key.
    The mock keeps it in our database so that several workers share the same view,
    which is what makes "accepted, then the worker crashed" safe to retry.
    """

    __tablename__ = "mock_pod_orders"

    idempotency_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    pod_order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
