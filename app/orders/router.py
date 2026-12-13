"""Checkout, order history and the Stripe webhook (Session 16).

POST /checkout          cart -> PENDING order + payment session; needs Idempotency-Key
GET  /orders            the caller's orders, newest first
GET  /orders/{id}       one of the caller's orders (404 for anyone else's)
POST /stripe/webhook    Stripe -> us; no Cognito token, identity is the signature
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime
from functools import lru_cache

from fastapi import APIRouter, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.auth import Identity, bearer_token, current_identity
from app.cart.designs import NOT_FOUND, OWNED, UNAUTHENTICATED, DesignChecker, get_design_checker
from app.cart.store import CartStore, CartUnavailable, Line, get_cart_store, user_key
from app.db import get_db
from app.orders.models import Order
from app.orders.payments import SignatureError, build_provider, verify_signature, webhook_secret
from app.orders.service import CartLine, OrderError, attach_payment_session, create_order, handle_event

router = APIRouter(tags=["orders"])


@lru_cache(maxsize=1)
def get_payment_provider():
    return build_provider()


def get_webhook_secret() -> str:
    return webhook_secret()


class CheckoutIn(BaseModel):
    success_url: str | None = Field(default=None, max_length=2048)
    cancel_url: str | None = Field(default=None, max_length=2048)


class OrderItemOut(BaseModel):
    product_id: uuid.UUID
    design_id: uuid.UUID | None
    name: str
    unit_price_cents: int
    quantity: int


class OrderOut(BaseModel):
    order_id: uuid.UUID
    status: str
    amount_cents: int
    currency: str
    checkout_url: str | None
    simulated_payment: bool
    created_at: datetime | None
    paid_at: datetime | None
    sent_to_pod_at: datetime | None
    items: list[OrderItemOut]


def _out(order: Order) -> dict[str, object]:
    return {
        "order_id": order.id,
        "status": order.status,
        "amount_cents": order.amount_cents,
        "currency": order.currency,
        "checkout_url": order.checkout_url if order.status == "PENDING" else None,
        "simulated_payment": order.simulated_payment,
        "created_at": order.created_at,
        "paid_at": order.paid_at,
        "sent_to_pod_at": order.sent_to_pod_at,
        "items": [
            {"product_id": i.product_id, "design_id": i.design_id, "name": i.name,
             "unit_price_cents": i.unit_price_cents, "quantity": i.quantity}
            for i in order.items
        ],
    }


def _allowed_redirect(url: str | None, fallback_env: str) -> str:
    """Redirects only to the configured site, so the endpoint cannot be used as an open redirect."""
    fallback = os.getenv(fallback_env, "http://localhost:5173/")
    if not url:
        return fallback
    allowed = [o.rstrip("/") for o in os.getenv("CORS_ALLOW_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
    return url if any(url == o or url.startswith(o + "/") for o in allowed) else fallback


@router.post("/checkout", response_model=OrderOut, status_code=201)
def checkout(
    payload: CheckoutIn,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=80),
    identity: Identity = Depends(current_identity),
    token: str = Depends(bearer_token),
    store: CartStore = Depends(get_cart_store),
    checker: DesignChecker = Depends(get_design_checker),
    provider=Depends(get_payment_provider),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    if os.getenv("ORDERS_ENABLED", "true").lower() != "true":
        # Deployed without the queues and workers: taking orders nobody would process is worse than a clear 503.
        raise OrderError(503, "ORDERS_DISABLED", "Checkout is not available right now.")
    if not idempotency_key or len(idempotency_key) < 8:
        raise OrderError(400, "IDEMPOTENCY_KEY_REQUIRED", "Send a unique Idempotency-Key header (8-80 characters).")
    owner = user_key(identity.issuer, identity.sub)
    existing = db.scalar(select(Order).where(Order.owner == owner, Order.idempotency_key == idempotency_key))
    if existing is None:
        try:
            snapshot = store.read(owner)
        except CartUnavailable:
            raise OrderError(503, "CART_UNAVAILABLE", "The cart is temporarily unavailable. Please try again.", {"Retry-After": "5"}) from None
        lines: list[CartLine] = []
        for line_id, quantity in snapshot.lines.items():
            try:
                line = Line.parse(line_id)
            except ValueError:
                continue
            lines.append(CartLine(line.product_id, line.design_id, quantity))
        # Designs can be deleted after they were added, so ownership is checked again here.
        for design_id in {l.design_id for l in lines if l.design_id is not None}:
            verdict = checker.check(design_id, token)
            if verdict == NOT_FOUND:
                raise OrderError(409, "DESIGN_NOT_FOUND", "A design in your cart is no longer in your account.")
            if verdict == UNAUTHENTICATED:
                raise OrderError(401, "UNAUTHENTICATED", "A valid access token is required.")
            if verdict != OWNED:
                raise OrderError(503, "DESIGN_CHECK_UNAVAILABLE", "Designs cannot be checked right now.", {"Retry-After": "5"})
        order, _ = create_order(db, owner, idempotency_key, lines)
    else:
        order = existing
    if order.status == "PENDING":
        order = attach_payment_session(
            db, order, provider,
            success_url=_allowed_redirect(payload.success_url, "CHECKOUT_SUCCESS_URL"),
            cancel_url=_allowed_redirect(payload.cancel_url, "CHECKOUT_CANCEL_URL"),
        )
    return _out(order)


@router.get("/orders", response_model=list[OrderOut])
def list_orders(identity: Identity = Depends(current_identity), db: Session = Depends(get_db)) -> list[dict[str, object]]:
    owner = user_key(identity.issuer, identity.sub)
    rows = db.scalars(select(Order).where(Order.owner == owner).order_by(Order.created_at.desc()).limit(20))
    return [_out(o) for o in rows]


@router.get("/orders/{order_id}", response_model=OrderOut)
def get_order(order_id: uuid.UUID, identity: Identity = Depends(current_identity), db: Session = Depends(get_db)) -> dict[str, object]:
    order = db.get(Order, order_id)
    if order is None or order.owner != user_key(identity.issuer, identity.sub):
        raise OrderError(404, "ORDER_NOT_FOUND", "Order not found.")  # 404, not 403: do not reveal it exists
    return _out(order)


@router.post("/stripe/webhook")
async def stripe_webhook(
    request: Request,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
    secret: str = Depends(get_webhook_secret),
    store: CartStore = Depends(get_cart_store),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    if not secret:
        raise OrderError(503, "WEBHOOK_NOT_CONFIGURED", "Webhook secret is not configured.")
    payload = await request.body()  # the raw bytes: re-serialised JSON would break the signature
    try:
        event = verify_signature(payload, stripe_signature, secret)
    except SignatureError:
        raise OrderError(400, "BAD_SIGNATURE", "Signature verification failed.") from None
    # Database and Redis calls are blocking: run them in the thread pool, not on the event loop.
    outcome = await run_in_threadpool(_apply_webhook, db, store, event)
    return {"received": True, "outcome": outcome}


def _apply_webhook(db: Session, store: CartStore, event: dict) -> str:
    try:
        outcome = handle_event(db, event)
    except OperationalError:
        db.rollback()
        # Database down: 500 makes Stripe retry later, which is safe because handling is idempotent.
        raise OrderError(500, "TEMPORARY_FAILURE", "Try again later.") from None
    if outcome == "paid":
        order_id = ((event.get("data") or {}).get("object") or {}).get("metadata", {}).get("order_id")
        order = db.get(Order, uuid.UUID(order_id)) if order_id else None
        if order is not None:
            try:
                store.clear(order.owner)  # empty the cart only once payment is confirmed
            except CartUnavailable:
                pass  # the cart expires on its own; payment handling must not fail for it
    return outcome
