"""Downstream providers called by the workers: print-on-demand (POD) and e-mail.

POD_MODE=mock (the only mode implemented) uses MockPod: it behaves like a provider that
dedupes by Idempotency-Key and fails sometimes, so retries, the dead-letter queue and
idempotency can be exercised.  A real provider would be another class with the same
`submit` method.

EMAIL_BACKEND=log writes the message to the log instead of sending it.  EMAIL_BACKEND=ses
sends with Amazon SES (needs a verified sender; in the SES sandbox also verified recipients).
"""

from __future__ import annotations

import json
import logging
import os
import random
import uuid
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.orders.models import MockPodOrder, Order

log = logging.getLogger("productservice.orders")


class TransientPodError(Exception):
    """Worth retrying: timeout, 5xx, throttling."""


class PermanentPodError(Exception):
    """Retrying will not help: the provider rejected the order."""


class MockPod:
    def __init__(
        self,
        *,
        transient_failure_rate: float = 0.0,
        permanent_failure_rate: float = 0.0,
        ambiguous_timeout_rate: float = 0.0,
        rng: random.Random | None = None,
        permanent_orders: Callable[[uuid.UUID], bool] | None = None,
    ) -> None:
        self.transient_failure_rate = transient_failure_rate
        self.permanent_failure_rate = permanent_failure_rate
        # The provider accepts the order but the response is lost (timeout after accept):
        # the caller sees an error although the order exists.  Only an idempotency key makes
        # the retry safe.
        self.ambiguous_timeout_rate = ambiguous_timeout_rate
        self.rng = rng or random.Random()
        # Decides once per order whether the provider will always reject it.
        self._permanent = permanent_orders or (lambda order_id: (uuid.UUID(str(order_id)).int % 10_000) / 10_000 < self.permanent_failure_rate)
        self.calls = 0
        self.created = 0
        self.deduplicated = 0
        self.transient_errors = 0
        self.ambiguous_timeouts = 0

    def submit(self, db: Session, order: Order, idempotency_key: str) -> str:
        """Create (or return the existing) provider order.  Commits its own row, like a
        remote provider that has already accepted the request even if we crash next."""
        self.calls += 1
        if self._permanent(order.id):
            raise PermanentPodError("provider rejected the artwork")
        if self.transient_failure_rate and self.rng.random() < self.transient_failure_rate:
            self.transient_errors += 1
            raise TransientPodError("provider timeout")
        existing = db.scalar(select(MockPodOrder).where(MockPodOrder.idempotency_key == idempotency_key))
        if existing is not None:
            self.deduplicated += 1
            return existing.pod_order_id
        row = MockPodOrder(idempotency_key=idempotency_key, pod_order_id="pod_" + uuid.uuid4().hex[:16], order_id=order.id)
        db.add(row)
        try:
            db.commit()
        except IntegrityError:  # another worker created it at the same moment
            db.rollback()
            self.deduplicated += 1
            return db.scalar(select(MockPodOrder.pod_order_id).where(MockPodOrder.idempotency_key == idempotency_key))
        self.created += 1
        if self.ambiguous_timeout_rate and self.rng.random() < self.ambiguous_timeout_rate:
            self.ambiguous_timeouts += 1
            raise TransientPodError("provider timeout after accepting the order")
        return row.pod_order_id


def build_pod() -> MockPod:
    mode = os.getenv("POD_MODE", "mock")
    if mode != "mock":
        raise RuntimeError(f"POD_MODE={mode!r} is not implemented; only 'mock' exists")
    return MockPod(
        transient_failure_rate=float(os.getenv("POD_TRANSIENT_FAILURE_RATE", "0")),
        permanent_failure_rate=float(os.getenv("POD_PERMANENT_FAILURE_RATE", "0")),
        ambiguous_timeout_rate=float(os.getenv("POD_AMBIGUOUS_TIMEOUT_RATE", "0")),
    )


class LogEmail:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, order: Order, kind: str) -> None:
        self.sent.append((str(order.id), kind))
        log.info(json.dumps({"event": "email", "backend": "log", "order": str(order.id), "kind": kind}))


class SesEmail:
    def __init__(self, sender: str, recipient: str, client=None) -> None:
        if client is None:
            import boto3

            client = boto3.client("ses")
        self.client = client
        self.sender = sender
        self.recipient = recipient

    def send(self, order: Order, kind: str) -> None:
        subject = {"order_sent": "Your order is being printed"}.get(kind, "Order update")
        self.client.send_email(
            Source=self.sender,
            Destination={"ToAddresses": [self.recipient]},
            Message={
                "Subject": {"Data": subject},
                "Body": {"Text": {"Data": f"Order {order.id}: {kind.replace('_', ' ')}."}},
            },
        )


def build_email() -> LogEmail | SesEmail:
    if os.getenv("EMAIL_BACKEND", "log") == "ses":
        return SesEmail(os.environ["EMAIL_SENDER"], os.environ["EMAIL_TEST_RECIPIENT"])
    return LogEmail()
