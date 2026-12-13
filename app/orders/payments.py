"""Payment provider: Stripe Checkout, plus a clearly labelled simulated provider.

* StripeCheckout talks to the Stripe REST API with the standard library (no SDK), so
  the service gains no new dependency.  Used when STRIPE_SECRET_KEY is set.
* SimulatedCheckout returns a fake session (id starts with "cs_sim_").  It exists for
  local development, tests and load tests of the asynchronous pipeline; no money moves.
  Orders created this way have simulated_payment = true.

Webhook signatures follow Stripe's scheme: header `Stripe-Signature: t=<unix>,v1=<hex>`,
v1 = HMAC-SHA256(webhook_secret, f"{t}.{raw_body}").  Verification is never skipped: if
no webhook secret is configured the endpoint refuses every event.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass

SIGNATURE_TOLERANCE_SECONDS = 300
STRIPE_API = "https://api.stripe.com/v1"


class SignatureError(Exception):
    """The webhook did not come from Stripe (bad, missing or stale signature)."""


class PaymentUnavailable(Exception):
    """The payment provider could not be reached or refused the request."""


def sign_payload(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    """Build a Stripe-Signature header value (used by tests and the load generator)."""
    ts = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def verify_signature(
    payload: bytes,
    header: str | None,
    secret: str,
    *,
    tolerance: int = SIGNATURE_TOLERANCE_SECONDS,
    now: Callable[[], float] = time.time,
) -> dict:
    """Return the parsed event, or raise SignatureError.  `payload` must be the raw body."""
    if not secret:
        raise SignatureError("webhook secret not configured")
    if not header:
        raise SignatureError("missing Stripe-Signature header")
    timestamp: int | None = None
    candidates: list[str] = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError:
                raise SignatureError("bad timestamp") from None
        elif key == "v1":
            candidates.append(value)
    if timestamp is None or not candidates:
        raise SignatureError("malformed Stripe-Signature header")
    if abs(now() - timestamp) > tolerance:
        raise SignatureError("timestamp outside tolerance (possible replay)")
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, c) for c in candidates):
        raise SignatureError("signature mismatch")
    try:
        event = json.loads(payload)
    except ValueError:
        raise SignatureError("body is not JSON") from None
    if not isinstance(event, dict) or "id" not in event or "type" not in event:
        raise SignatureError("not a Stripe event")
    return event


@dataclass(frozen=True)
class LineForPayment:
    name: str
    unit_amount_cents: int
    quantity: int


@dataclass(frozen=True)
class CheckoutSession:
    id: str
    url: str
    simulated: bool


class SimulatedCheckout:
    simulated = True

    def __init__(self, base_url: str = "") -> None:
        self.base_url = base_url.rstrip("/")

    def create_session(self, *, order_id: uuid.UUID, currency: str, lines: list[LineForPayment],
                       success_url: str, cancel_url: str, idempotency_key: str) -> CheckoutSession:
        session_id = "cs_sim_" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:24]
        url = f"{self.base_url}/simulated-checkout?session_id={session_id}&order_id={order_id}"
        return CheckoutSession(id=session_id, url=url, simulated=True)

    def get_session(self, session_id: str) -> dict | None:
        return None  # nothing to reconcile against: no real payment exists


Opener = Callable[[urllib.request.Request, float], bytes]


def _default_open(request: urllib.request.Request, timeout: float) -> bytes:
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (fixed https host)
        return response.read()


class StripeCheckout:
    simulated = False

    def __init__(self, secret_key: str, *, opener: Opener = _default_open, timeout: float = 10.0) -> None:
        self._key = secret_key
        self._open = opener
        self._timeout = timeout

    def _request(self, method: str, path: str, form: dict[str, str] | None = None,
                 idempotency_key: str | None = None) -> dict:
        data = urllib.parse.urlencode(form).encode() if form else None
        request = urllib.request.Request(f"{STRIPE_API}{path}", data=data, method=method)
        request.add_header("Authorization", f"Bearer {self._key}")
        if data is not None:
            request.add_header("Content-Type", "application/x-www-form-urlencoded")
        if idempotency_key:
            request.add_header("Idempotency-Key", idempotency_key)
        try:
            return json.loads(self._open(request, self._timeout))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise PaymentUnavailable(str(exc)) from exc

    def create_session(self, *, order_id: uuid.UUID, currency: str, lines: list[LineForPayment],
                       success_url: str, cancel_url: str, idempotency_key: str) -> CheckoutSession:
        form: dict[str, str] = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": str(order_id),
            "metadata[order_id]": str(order_id),
            # Session metadata is not copied to the PaymentIntent; refunds/disputes need it there too.
            "payment_intent_data[metadata][order_id]": str(order_id),
        }
        for i, line in enumerate(lines):
            form[f"line_items[{i}][quantity]"] = str(line.quantity)
            form[f"line_items[{i}][price_data][currency]"] = currency.lower()
            form[f"line_items[{i}][price_data][unit_amount]"] = str(line.unit_amount_cents)
            form[f"line_items[{i}][price_data][product_data][name]"] = line.name[:250]
        body = self._request("POST", "/checkout/sessions", form, idempotency_key=idempotency_key)
        if "id" not in body or "url" not in body:
            raise PaymentUnavailable(body.get("error", {}).get("message", "unexpected Stripe response"))
        return CheckoutSession(id=body["id"], url=body["url"], simulated=False)

    def get_session(self, session_id: str) -> dict | None:
        return self._request("GET", f"/checkout/sessions/{urllib.parse.quote(session_id)}")


def build_provider() -> SimulatedCheckout | StripeCheckout:
    key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if key:
        return StripeCheckout(key)
    return SimulatedCheckout(os.getenv("SIMULATED_CHECKOUT_BASE_URL", ""))


def webhook_secret() -> str:
    return os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
