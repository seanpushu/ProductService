"""Cart API (Session 15).  Every route needs a Cognito access token.

GET    /cart                     the caller's cart, priced with *current* database prices
POST   /cart/items               add a product (optionally with one of the caller's designs)
PATCH  /cart/items/{line_id}     set the quantity of a line already in the cart
DELETE /cart/items/{line_id}     remove a line (idempotent)
DELETE /cart                     empty the cart

Add-to-cart follows the flow from class:
  1. who is calling            -> verified access token (app/auth.py)
  2. is the product real       -> database: exists and ACTIVE (the client's word is not trusted)
  3. is the design theirs      -> DesignService API with the caller's token (app/cart/designs.py)
  4. same product+design?      -> same Hash field, quantity goes up (Lua, atomic)
  5. write + refresh TTL       -> return the updated cart
"""

from __future__ import annotations

import json
import logging
import time
import uuid

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import Identity, bearer_token, current_identity
from app.cart.designs import NOT_FOUND, OWNED, UNAUTHENTICATED, DesignChecker, get_design_checker
from app.cart.store import CART_FULL, QUANTITY_LIMIT, CartStore, Line, Snapshot, get_cart_store, user_key
from app.db import get_db
from app.models import Product

log = logging.getLogger("productservice.cart")
if not log.handlers:  # one JSON line per cart operation on stdout (CloudWatch Logs)
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

router = APIRouter(prefix="/cart", tags=["cart"])


class CartError(Exception):
    """An expected refusal, rendered as {"code", "message"} by the handler in app/main.py."""

    def __init__(self, status_code: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers or {}


# -- schemas ---------------------------------------------------------------------------


class AddItem(BaseModel):
    product_id: uuid.UUID
    design_id: uuid.UUID | None = None
    quantity: int = Field(default=1, ge=1, le=99, description="How many to add; the per-line limit is checked too")


class UpdateItem(BaseModel):
    quantity: int = Field(ge=1, le=99, description="New quantity; use DELETE to remove the line")


class CartLineOut(BaseModel):
    line_id: str
    product_id: uuid.UUID
    design_id: uuid.UUID | None
    quantity: int
    name: str | None
    image_url: str | None
    unit_price_cents: int | None = Field(description="Current price from the database, not the price when added")
    currency: str | None
    line_total_cents: int
    available: bool
    unavailable_reason: str | None


class CartOut(BaseModel):
    items: list[CartLineOut]
    item_count: int
    subtotal_cents: int
    currency: str
    expires_in_seconds: int = Field(description="Seconds until the cart expires if untouched (0 = empty cart)")
    max_lines: int
    max_quantity: int


# -- helpers ---------------------------------------------------------------------------


def _owner(identity: Identity) -> str:
    return user_key(identity.issuer, identity.sub)


def _parse_line(line_id: str) -> Line:
    try:
        return Line.parse(line_id)
    except ValueError:
        raise CartError(404, "LINE_NOT_FOUND", "This item is not in your cart.") from None


def _log(op: str, owner: str, started: float, **fields: object) -> None:
    record = {"event": "cart_op", "op": op, "user": owner[:8], "ms": round((time.perf_counter() - started) * 1000, 1)}
    record.update(fields)
    log.info(json.dumps(record, default=str))


def _price(snapshot: Snapshot, db: Session, store: CartStore) -> dict[str, object]:
    """Turn {line_id: quantity} into a priced cart using today's database rows."""
    parsed: list[tuple[Line, int]] = []
    for line_id, quantity in snapshot.lines.items():
        try:
            parsed.append((Line.parse(line_id), quantity))
        except ValueError:
            continue  # not written by this service; ignore rather than fail the whole cart
    ids = {line.product_id for line, _ in parsed}
    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ids)))} if ids else {}

    currency = next((p.currency for p in products.values() if p.status == "ACTIVE"), "USD")
    items: list[dict[str, object]] = []
    for line, quantity in parsed:
        product = products.get(line.product_id)
        reason = None
        if product is None:
            reason = "PRODUCT_REMOVED"
        elif product.status != "ACTIVE":
            reason = "PRODUCT_INACTIVE"
        elif product.currency != currency:
            reason = "CURRENCY_MISMATCH"
        available = reason is None
        items.append(
            {
                "line_id": line.line_id,
                "product_id": line.product_id,
                "design_id": line.design_id,
                "quantity": quantity,
                "name": product.name if product else None,
                "image_url": product.image_url if product else None,
                "unit_price_cents": product.price_cents if product else None,
                "currency": product.currency if product else None,
                "line_total_cents": product.price_cents * quantity if available and product else 0,
                "available": available,
                "unavailable_reason": reason,
            }
        )
    items.sort(key=lambda i: ((i["name"] or "~"), i["line_id"]))
    return {
        "items": items,
        "item_count": sum(i["quantity"] for i in items if i["available"]),
        "subtotal_cents": sum(i["line_total_cents"] for i in items),
        "currency": currency,
        "expires_in_seconds": snapshot.ttl_seconds,
        "max_lines": store.max_lines,
        "max_quantity": store.max_quantity,
    }


# -- routes ----------------------------------------------------------------------------


@router.get("", response_model=CartOut)
def get_cart(
    identity: Identity = Depends(current_identity),
    store: CartStore = Depends(get_cart_store),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    started = time.perf_counter()
    owner = _owner(identity)
    cart = _price(store.read(owner), db, store)
    _log("read", owner, started, lines=len(cart["items"]))
    return cart


@router.post("/items", response_model=CartOut)
def add_item(
    payload: AddItem,
    identity: Identity = Depends(current_identity),
    token: str = Depends(bearer_token),
    store: CartStore = Depends(get_cart_store),
    checker: DesignChecker = Depends(get_design_checker),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    started = time.perf_counter()
    owner = _owner(identity)

    product = db.get(Product, payload.product_id)
    if product is None:
        raise CartError(404, "PRODUCT_NOT_FOUND", "This product does not exist.")
    if product.status != "ACTIVE":
        raise CartError(409, "PRODUCT_UNAVAILABLE", "This product is not on sale right now.")

    if payload.design_id is not None:
        verdict = checker.check(payload.design_id, token)
        if verdict == NOT_FOUND:
            raise CartError(404, "DESIGN_NOT_FOUND", "That design is not in your account.")
        if verdict == UNAUTHENTICATED:
            raise CartError(401, "UNAUTHENTICATED", "A valid access token is required.")
        if verdict != OWNED:
            raise CartError(
                503, "DESIGN_CHECK_UNAVAILABLE", "Designs cannot be checked right now. Please try again.",
                {"Retry-After": "5"},
            )

    line = Line(payload.product_id, payload.design_id)
    result = store.add(owner, line, payload.quantity)
    if result.status == CART_FULL:
        raise CartError(409, "CART_FULL", f"A cart can hold at most {store.max_lines} different items.")
    if result.status == QUANTITY_LIMIT:
        raise CartError(
            409, "QUANTITY_LIMIT",
            f"You can buy at most {store.max_quantity} of one item; this cart already has {result.quantity}.",
        )
    _log("add", owner, started, line=line.line_id, added=payload.quantity, quantity=result.quantity,
         with_design=payload.design_id is not None)
    return _price(store.read(owner), db, store)


@router.patch("/items/{line_id}", response_model=CartOut)
def update_item(
    line_id: str,
    payload: UpdateItem,
    identity: Identity = Depends(current_identity),
    store: CartStore = Depends(get_cart_store),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    started = time.perf_counter()
    owner = _owner(identity)
    line = _parse_line(line_id)
    if payload.quantity > store.max_quantity:
        raise CartError(409, "QUANTITY_LIMIT", f"You can buy at most {store.max_quantity} of one item.")
    if not store.set_quantity(owner, line, payload.quantity):
        raise CartError(404, "LINE_NOT_FOUND", "This item is not in your cart.")
    _log("set", owner, started, line=line.line_id, quantity=payload.quantity)
    return _price(store.read(owner), db, store)


@router.delete("/items/{line_id}", response_model=CartOut)
def remove_item(
    line_id: str,
    identity: Identity = Depends(current_identity),
    store: CartStore = Depends(get_cart_store),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    started = time.perf_counter()
    owner = _owner(identity)
    line = _parse_line(line_id)
    removed = store.remove(owner, line)
    _log("remove", owner, started, line=line.line_id, removed=removed)
    return _price(store.read(owner), db, store)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def clear_cart(
    identity: Identity = Depends(current_identity),
    store: CartStore = Depends(get_cart_store),
) -> Response:
    started = time.perf_counter()
    owner = _owner(identity)
    store.clear(owner)
    _log("clear", owner, started)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
