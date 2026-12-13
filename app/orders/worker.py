"""Background processes for the order pipeline.  Same image as the API, different command:

    python -m app.orders.worker publisher      # outbox -> SQS every second; reconcile every 5 min
    python -m app.orders.worker fulfillment    # payment-success queue -> POD
    python -m app.orders.worker notification   # notification queue -> e-mail
    python -m app.orders.worker reconcile      # one pass of the repair job

Configuration: DATABASE_URL, PAYMENT_SUCCESS_QUEUE_URL, NOTIFICATION_QUEUE_URL, AWS_REGION,
POD_MODE / POD_*_RATE, EMAIL_BACKEND, STRIPE_SECRET_KEY (reconcile), RECONCILE_INTERVAL_SECONDS
(0 turns the reconcile pass inside the publisher off).

Every batch also prints one CloudWatch Embedded Metric Format line, so CloudWatch Logs turns
outcomes into metrics (namespace Govalley/Orders) without any extra API calls.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time

from app.db import Base, SessionLocal, engine
from app.orders import models  # noqa: F401  (registers tables)
from app.orders.models import TOPIC_NOTIFICATION, TOPIC_PAYMENT_SUCCESS
from app.orders.payments import build_provider
from app.orders.providers import build_email, build_pod
from app.orders.queues import SqsQueue
from app.orders.service import fulfill, notify, publish_outbox, reconcile, run_worker_once

_running = True


def _stop(*_: object) -> None:
    global _running
    _running = False  # finish the current batch, then exit (ECS sends SIGTERM on deploys)


def emit_metrics(role: str, counts: dict[str, int]) -> None:
    """One CloudWatch Embedded Metric Format record: the awslogs driver ships it, CloudWatch
    extracts the numbers as metrics (dimension Role)."""
    if not counts:
        return
    record = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "Govalley/Orders",
                "Dimensions": [["Role"]],
                "Metrics": [{"Name": name, "Unit": "Count"} for name in counts],
            }],
        },
        "Role": role,
        **counts,
    }
    print(json.dumps(record), flush=True)


def _queue(env: str) -> SqsQueue:
    url = os.environ.get(env, "").strip()
    if not url:
        sys.exit(f"{env} is not set")
    return SqsQueue(url)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in {"publisher", "fulfillment", "notification", "reconcile"}:
        print(__doc__)
        return 2
    role = argv[1]
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    Base.metadata.create_all(bind=engine)
    print(json.dumps({"event": "worker_start", "role": role}), flush=True)

    if role == "reconcile":
        db = SessionLocal()
        try:
            print(json.dumps({"event": "reconcile_done", **reconcile(db, build_provider())}), flush=True)
        finally:
            db.close()
        return 0

    if role == "publisher":
        queues = {TOPIC_PAYMENT_SUCCESS: _queue("PAYMENT_SUCCESS_QUEUE_URL"), TOPIC_NOTIFICATION: _queue("NOTIFICATION_QUEUE_URL")}
        interval = float(os.getenv("OUTBOX_POLL_SECONDS", "1"))
        reconcile_every = float(os.getenv("RECONCILE_INTERVAL_SECONDS", "300"))
        provider = build_provider()
        next_reconcile = time.monotonic() + reconcile_every
        while _running:
            db = SessionLocal()
            try:
                sent = publish_outbox(db, queues)
                if sent:
                    emit_metrics("publisher", {"OutboxPublished": sent})
                if reconcile_every > 0 and time.monotonic() >= next_reconcile:
                    next_reconcile = time.monotonic() + reconcile_every
                    counts = reconcile(db, provider)
                    emit_metrics("reconcile", {
                        "ReconciledPaid": counts["paid"], "ReconciledExpired": counts["expired"],
                        "Requeued": counts["requeued"], "NeedsAttention": counts["needs_attention"]})
            except Exception as exc:  # noqa: BLE001 - database or SQS hiccup: wait and retry
                print(json.dumps({"event": "publisher_error", "error": str(exc)[:300]}), flush=True)
                db.rollback()
                sent = 0
                time.sleep(5)
            finally:
                db.close()
            if sent == 0:
                time.sleep(interval)
        return 0

    if role == "fulfillment":
        queue, pod = _queue("PAYMENT_SUCCESS_QUEUE_URL"), build_pod()
        handler = lambda db, body: fulfill(db, pod, body)  # noqa: E731
    else:
        queue, email = _queue("NOTIFICATION_QUEUE_URL"), build_email()
        handler = lambda db, body: notify(db, email, body)  # noqa: E731
    while _running:
        try:
            counts = run_worker_once(SessionLocal, queue, handler)
        except Exception as exc:  # noqa: BLE001 - SQS unreachable: wait and retry
            print(json.dumps({"event": "worker_error", "role": role, "error": str(exc)[:300]}), flush=True)
            time.sleep(5)
            continue
        emit_metrics(role, {f"Outcome_{name}": n for name, n in counts.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
