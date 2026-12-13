#!/usr/bin/env python
"""Simulated checkout workflows for the SQS order-fulfillment pipeline (Session 16).

Runs the production order code end to end, injects the failures that happen in real
systems, and reports how many paid orders were processed successfully:

    POST /checkout -> POST /stripe/webhook (signed) -> outbox publisher
        -> payment-success queue -> fulfillment worker -> print-on-demand provider
        -> notification queue    -> notification worker -> e-mail
    plus the reconcile job.

The HTTP calls go through the real FastAPI app (TestClient), the database is a real
PostgreSQL, and every step is the code the ECS services run.  Simulated: Stripe (a
ledger that signs its events with a test secret), the print provider (MockPod) and
e-mail.  Queues are either

    --queues memory  MemoryQueue, SQS Standard semantics (visibility timeout, redrive to
                     a dead-letter queue after 3 receives, duplicate delivery); virtual
                     time, so hours of retries and reconciliation run in about a minute
    --queues sqs     Amazon SQS (or an SQS emulator with --sqs-endpoint); real time with
                     a compressed timeline.  --create-queues makes temporary queues with
                     dead-letter queues and deletes them afterwards.

"Successful order processing" = a paid order reached the print provider exactly once
and the customer was notified.  Orders the provider permanently rejects cannot succeed;
they must end up parked in the dead-letter queue for a human, never lost silently.

--compare runs two broken designs with the same seed and fault rates, for contrast:
    at_most_once    delete the message before processing; no retries; no reconcile
    no_idempotency  retries, but the provider call and the e-mail carry no idempotency

Usage:
    DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/orders_sim \\
        python scripts/simulate_checkouts.py --orders 2000 --seed 7 --compare --json out.json
"""

import argparse
import heapq
import itertools
import json
import logging
import os
import platform
import random
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ISSUER = "https://sim.local"
WEBHOOK_SECRET = "whsec_simulation_only"

# Durations in seconds.  "virtual" is a realistic timeline; "realtime" is compressed so a
# run against real SQS finishes in minutes.
PROFILES = {
    "virtual": dict(arrival_window=1800, pay_delay=(20, 300), async_delay=(600, 3600), expire_after=3600,
                    network=(0.2, 3.0), dup_delay=(5, 600), retry_500_delay=(60, 900), reorder_delay=(1, 120),
                    reconcile_every=300, pending_after=1800, paid_after=600, visibility=30,
                    backoff=(1.0, 2.0, 4.0), settle=2700, max_drain=10800, tick=1.0),
    "realtime": dict(arrival_window=90, pay_delay=(1, 10), async_delay=(20, 60), expire_after=120,
                     network=(0.05, 0.5), dup_delay=(1, 20), retry_500_delay=(5, 20), reorder_delay=(1, 5),
                     reconcile_every=15, pending_after=60, paid_after=30, visibility=8,
                     backoff=(0.2, 0.4, 0.8), settle=60, max_drain=600, tick=0.25),
}

KINDS = (("card", 0.88), ("async_paid", 0.04), ("async_failed", 0.02), ("abandoned", 0.06))
PAYING = {"card", "async_paid"}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--database-url", default=os.getenv("DATABASE_URL", ""))
    p.add_argument("--orders", type=int, default=2000)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--mode", choices=["hardened", "at_most_once", "no_idempotency"], default="hardened")
    p.add_argument("--compare", action="store_true", help="also run the two broken designs")
    p.add_argument("--queues", choices=["memory", "sqs"], default="memory")
    p.add_argument("--sqs-endpoint", default=None, help="e.g. http://localhost:5000 for an SQS emulator")
    p.add_argument("--region", default=os.getenv("AWS_REGION", "us-east-1"))
    p.add_argument("--create-queues", action="store_true", help="create temporary SQS queues + DLQs")
    p.add_argument("--payment-queue-url", default=os.getenv("PAYMENT_SUCCESS_QUEUE_URL"))
    p.add_argument("--notification-queue-url", default=os.getenv("NOTIFICATION_QUEUE_URL"))
    p.add_argument("--payment-dlq-url", default=os.getenv("PAYMENT_SUCCESS_DLQ_URL"))
    p.add_argument("--notification-dlq-url", default=os.getenv("NOTIFICATION_DLQ_URL"))
    p.add_argument("--fulfillment-workers", type=int, default=2)
    # fault rates
    p.add_argument("--webhook-duplicate", type=float, default=0.05, help="Stripe delivers an event twice")
    p.add_argument("--webhook-lost", type=float, default=0.01, help="an event never arrives")
    p.add_argument("--webhook-500", type=float, default=0.02, help="our database fails mid-webhook")
    p.add_argument("--reorder", type=float, default=0.30, help="async payment events arrive out of order")
    p.add_argument("--double-click", type=float, default=0.03, help="checkout submitted twice")
    p.add_argument("--queue-duplicate", type=float, default=0.05, help="queue delivers a message again")
    p.add_argument("--publisher-crash", type=float, default=0.01, help="publisher dies after sending a batch")
    p.add_argument("--pod-transient", type=float, default=0.15, help="provider timeout / 5xx before accepting")
    p.add_argument("--pod-ambiguous", type=float, default=0.03, help="provider accepts, response is lost")
    p.add_argument("--pod-permanent", type=float, default=0.005, help="provider rejects the order for good")
    p.add_argument("--worker-crash", type=float, default=0.02, help="worker dies after the provider accepted")
    p.add_argument("--email-fail", type=float, default=0.03, help="e-mail send fails")
    p.add_argument("--json", type=Path, help="write the results here")
    p.add_argument("--keep", action="store_true", help="keep the simulated rows in the database")
    return p.parse_args()


def check_database_url(url: str) -> None:
    if not url:
        sys.exit("Set DATABASE_URL (or --database-url) to a throwaway PostgreSQL database.")
    name = urlparse(url).path.lstrip("/")
    if not (name.endswith("_test") or name.endswith("_sim")):
        sys.exit("Refusing to run: the database name must end in _test or _sim (never the production database).")


# -- plan: everything random is drawn up front, so every mode sees the same workload ------


@dataclass
class Delivery:
    at: float
    event_index: int
    fail_500: bool = False
    is_duplicate: bool = False
    is_retry: bool = False


@dataclass
class Spec:
    index: int
    t_create: float
    lines: list[tuple[int, int]]
    kind: str
    t_pay: float
    t_async: float | None
    double_click: bool
    permanent_reject: bool
    events: list[tuple[str, str]] = field(default_factory=list)   # (type, payment_status)
    deliveries: list[Delivery] = field(default_factory=list)
    lost_events: int = 0
    order_id: uuid.UUID | None = None
    session_id: str | None = None


def make_plan(args, P) -> list[Spec]:
    rng = random.Random(args.seed)
    names, weights = zip(*KINDS)
    specs = []
    for i in range(args.orders):
        t_create = rng.uniform(0, P["arrival_window"])
        n_lines = rng.choice((1, 1, 2, 2, 3))
        lines = [(pi, rng.randint(1, 3)) for pi in rng.sample(range(6), n_lines)]
        kind = rng.choices(names, weights)[0]
        t_pay = t_create + rng.uniform(*P["pay_delay"])
        t_async = t_pay + rng.uniform(*P["async_delay"]) if kind.startswith("async") else None
        spec = Spec(i, t_create, lines, kind, t_pay, t_async,
                    double_click=rng.random() < args.double_click,
                    permanent_reject=rng.random() < args.pod_permanent)
        if kind == "card":
            timeline = [("checkout.session.completed", "paid", t_pay)]
        elif kind == "async_paid":
            timeline = [("checkout.session.completed", "unpaid", t_pay),
                        ("checkout.session.async_payment_succeeded", "paid", t_async)]
        elif kind == "async_failed":
            timeline = [("checkout.session.completed", "unpaid", t_pay),
                        ("checkout.session.async_payment_failed", "unpaid", t_async)]
        else:
            timeline = [("checkout.session.expired", "unpaid", t_create + P["expire_after"])]
        reorder = kind.startswith("async") and rng.random() < args.reorder
        for k, (etype, status, t_event) in enumerate(timeline):
            spec.events.append((etype, status))
            if rng.random() < args.webhook_lost:
                spec.lost_events += 1
                continue
            at = t_event + rng.uniform(*P["network"])
            if reorder and k == 0:  # the first event shows up after the second one
                at = t_async + rng.uniform(*P["reorder_delay"])
            first = Delivery(at, k, fail_500=rng.random() < args.webhook_500)
            spec.deliveries.append(first)
            if first.fail_500:  # Stripe retries a failed delivery later
                spec.deliveries.append(Delivery(at + rng.uniform(*P["retry_500_delay"]), k, is_retry=True))
            if rng.random() < args.webhook_duplicate:
                spec.deliveries.append(Delivery(at + rng.uniform(*P["dup_delay"]), k, is_duplicate=True))
        specs.append(spec)
    return specs


# -- clocks ------------------------------------------------------------------------------


class VirtualClock:
    """Seconds since the start of the run, advanced by the loop.  `extra` is backoff
    slept inside the current worker call, so recorded timestamps include it."""

    real = False

    def __init__(self) -> None:
        self.start = datetime.now(timezone.utc)
        self.t = 0.0
        self.extra = 0.0

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self.t + self.extra)

    def mono(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt

    def sleep(self, seconds: float) -> None:
        self.extra += seconds


class RealClock:
    real = True

    def __init__(self) -> None:
        self.start = datetime.now(timezone.utc)
        self._t0 = time.monotonic()
        self._next = 0.0
        self.extra = 0.0

    @property
    def t(self) -> float:
        return time.monotonic() - self._t0

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def mono(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self._next += dt
        delay = self._next - self.t
        if delay > 0:
            time.sleep(delay)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 2)


# -- one run -------------------------------------------------------------------------------


def run(mode: str, args, P) -> dict:
    from fastapi import Request
    from fastapi.testclient import TestClient
    from sqlalchemy import delete, func, select, update
    from sqlalchemy.exc import OperationalError

    import app.orders.router as order_router
    import app.orders.service as service
    from app.auth import Identity, bearer_token, current_identity
    from app.cart.designs import OWNED, get_design_checker
    from app.cart.store import Line, Snapshot, get_cart_store, user_key
    from app.db import SessionLocal
    from app.main import app
    from app.models import Product
    from app.orders.models import MockPodOrder, NotificationSent, Order, OrderItem, OutboxEvent, ProcessedEvent
    from app.orders.payments import CheckoutSession, sign_payload
    from app.orders.providers import LogEmail, MockPod
    from app.orders.queues import MemoryQueue, SqsQueue

    logging.getLogger("productservice.orders").setLevel(logging.WARNING)  # after import: service.py sets INFO
    run_tag = f"sim{args.seed}-{mode[:4]}-{uuid.uuid4().hex[:6]}"
    clock = RealClock() if args.queues == "sqs" else VirtualClock()
    real_now = service._now
    service._now = clock.now  # every timestamp the order code writes follows the run's clock
    specs = make_plan(args, P)
    faults: Counter = Counter()
    seen: Counter = Counter()
    per_order: dict[str, Counter] = defaultdict(Counter)
    paid_via: dict[str, str] = {}
    rng_pod, rng_crash, rng_email, rng_pub, rng_queue = (random.Random(args.seed * 100 + k) for k in range(5))

    # -- fakes for the HTTP layer -------------------------------------------------------
    carts: dict[str, dict[str, int]] = {}

    class Cart:
        def read(self, owner):
            return Snapshot(lines=dict(carts.get(owner, {})), ttl_seconds=3600)

        def clear(self, owner):
            carts.pop(owner, None)

    class Designs:
        def check(self, design_id, token):
            return OWNED

    class Ledger:
        """Simulated Stripe: creates sessions and knows each one's true state over time."""

        simulated = True

        def __init__(self) -> None:
            self.sessions: dict[str, dict] = {}
            self.by_key: dict[str, str] = {}

        def create_session(self, *, order_id, currency, lines, success_url, cancel_url, idempotency_key):
            sid = self.by_key.get(idempotency_key)
            if sid is None:
                sid = f"cs_sim_{run_tag}_{len(self.sessions)}"
                self.by_key[idempotency_key] = sid
                self.sessions[sid] = {"order_id": str(order_id)}
            return CheckoutSession(id=sid, url=f"https://sim.local/pay/{sid}", simulated=True)

        def plan(self, sid: str, spec: Spec) -> None:
            s = self.sessions[sid]
            s["complete_at"] = spec.t_pay if spec.kind != "abandoned" else None
            s["paid_at"] = spec.t_pay if spec.kind == "card" else (spec.t_async if spec.kind == "async_paid" else None)
            s["expired_at"] = spec.t_create + P["expire_after"] if spec.kind == "abandoned" else None

        def get_session(self, sid: str) -> dict | None:
            s = self.sessions.get(sid)
            if s is None:
                return None
            t = clock.mono()
            paid = s.get("paid_at") is not None and t >= s["paid_at"]
            if s.get("complete_at") is not None and t >= s["complete_at"]:
                status = "complete"
            elif s.get("expired_at") is not None and t >= s["expired_at"]:
                status = "expired"
            else:
                status = "open"
            return {"id": sid, "payment_status": "paid" if paid else "unpaid", "status": status,
                    "metadata": {"order_id": s["order_id"]}}

    ledger = Ledger()

    def fake_identity(request: Request) -> Identity:
        sub = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return Identity(issuer=ISSUER, sub=sub, username=sub)

    def fake_token(request: Request) -> str:
        return request.headers.get("Authorization", "").removeprefix("Bearer ").strip()

    app.dependency_overrides.update({
        current_identity: fake_identity,
        bearer_token: fake_token,
        get_cart_store: lambda: Cart(),
        get_design_checker: lambda: Designs(),
        order_router.get_payment_provider: lambda: ledger,
        order_router.get_webhook_secret: lambda: WEBHOOK_SECRET,
    })

    # -- queues -------------------------------------------------------------------------
    created_queue_urls: list[str] = []
    if args.queues == "memory":
        pay_q = MemoryQueue(visibility_timeout=P["visibility"], max_receives=3, duplicate_rate=args.queue_duplicate,
                            clock=clock.mono, rng=rng_queue)
        note_q = MemoryQueue(visibility_timeout=P["visibility"], max_receives=3, duplicate_rate=args.queue_duplicate,
                             clock=clock.mono, rng=random.Random(args.seed * 100 + 9))
        pay_dlq = note_dlq = None
        queue_label = "MemoryQueue (SQS Standard semantics, in-process)"
    else:
        import boto3

        sqs = boto3.client("sqs", region_name=args.region, endpoint_url=args.sqs_endpoint)
        urls = {"pay": args.payment_queue_url, "note": args.notification_queue_url,
                "pay_dlq": args.payment_dlq_url, "note_dlq": args.notification_dlq_url}
        if args.create_queues:
            for name in ("pay", "note"):
                dlq = sqs.create_queue(QueueName=f"govalley-{run_tag}-{name}-dlq",
                                       Attributes={"MessageRetentionPeriod": "1209600"})["QueueUrl"]
                arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
                main_q = sqs.create_queue(QueueName=f"govalley-{run_tag}-{name}", Attributes={
                    "VisibilityTimeout": str(int(P["visibility"])),
                    "RedrivePolicy": json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": "3"}),
                })["QueueUrl"]
                urls[name], urls[f"{name}_dlq"] = main_q, dlq
                created_queue_urls += [main_q, dlq]
        if not (urls["pay"] and urls["note"]):
            sys.exit("--queues sqs needs --create-queues or the queue URLs")
        pay_q = SqsQueue(urls["pay"], sqs, wait_seconds=0)
        note_q = SqsQueue(urls["note"], sqs, wait_seconds=0)
        pay_dlq = SqsQueue(urls["pay_dlq"], sqs, wait_seconds=0) if urls["pay_dlq"] else None
        note_dlq = SqsQueue(urls["note_dlq"], sqs, wait_seconds=0) if urls["note_dlq"] else None
        queue_label = f"Amazon SQS API ({args.sqs_endpoint or args.region})"

    class FaultyPublishQueue:
        """Arms a publisher crash after a sent batch; on real SQS also injects duplicates
        (Standard queues duplicate rarely on their own)."""

        armed = False

        def __init__(self, queue) -> None:
            self.queue = queue

        def send_batch(self, bodies):
            n = self.queue.send_batch(bodies)
            if args.queues == "sqs" and n:
                extra = [b for b in bodies[:n] if rng_pub.random() < args.queue_duplicate]
                if extra:
                    self.queue.send_batch(extra)
                    faults["queue_duplicate_injected"] += len(extra)
            if n and rng_pub.random() < args.publisher_crash:
                FaultyPublishQueue.armed = True
            return n

    publish_queues = {"payment-success": FaultyPublishQueue(pay_q), "notification": FaultyPublishQueue(note_q)}

    # -- provider, e-mail -----------------------------------------------------------------
    permanent_ids: set[uuid.UUID] = set()

    class CountingPod(MockPod):
        pass

    class NonIdempotentPod(MockPod):
        def submit(self, db, order, idempotency_key):  # a fresh key every call: no dedupe possible
            return super().submit(db, order, idempotency_key=f"{idempotency_key}-{uuid.uuid4().hex[:8]}")

    pod_cls = NonIdempotentPod if mode == "no_idempotency" else CountingPod
    pod = pod_cls(transient_failure_rate=args.pod_transient, ambiguous_timeout_rate=args.pod_ambiguous,
                  rng=rng_pod, permanent_orders=lambda oid: oid in permanent_ids)

    class FlakyEmail(LogEmail):
        def send(self, order, kind):
            if rng_email.random() < args.email_fail:
                faults["email_failure"] += 1
                raise ConnectionError("e-mail provider throttled")
            self.sent.append((str(order.id), kind))

    email = FlakyEmail()
    current: dict[str, str] = {}

    def backoff_sleep(seconds: float) -> None:
        per_order[current["order"]]["pod_retries"] += 1
        clock.sleep(seconds)

    def crash_draw() -> bool:
        crashed = rng_crash.random() < args.worker_crash
        if crashed:
            faults["worker_crash_after_accept"] += 1
            per_order[current["order"]]["crashes"] += 1
        return crashed

    backoff = () if mode == "at_most_once" else tuple(P["backoff"])

    def fulfill_handler(s, body):
        current["order"] = body["order_id"]
        per_order[body["order_id"]]["fulfill_calls"] += 1
        clock.extra = 0.0
        try:
            outcome = service.fulfill(s, pod, body, sleep=backoff_sleep, backoff=backoff, crash_after_submit=crash_draw)
        finally:
            clock.extra = 0.0
        seen[f"fulfill_{outcome}"] += 1
        return outcome

    def notify_handler(s, body):
        if mode == "no_idempotency":
            order = s.get(Order, uuid.UUID(body["order_id"]))
            email.send(order, str(body.get("kind")))
            outcome = "sent"
        else:
            outcome = service.notify(s, email, body)
        seen[f"notify_{outcome}"] += 1
        return outcome

    def worker_step(queue, handler) -> None:
        if mode != "at_most_once":
            for outcome, n in service.run_worker_once(SessionLocal, queue, handler).items():
                seen[f"worker_{outcome}"] += n
            return
        for message in queue.receive(10):
            queue.delete(message.receipt)  # acknowledged before the work is done
            s = SessionLocal()
            try:
                handler(s, message.body)
            except Exception:  # noqa: BLE001 - the message is gone: this work is lost
                s.rollback()
                seen["worker_lost"] += 1
            finally:
                s.close()

    # -- webhook delivery through the real endpoint -------------------------------------------
    real_handle_event = order_router.handle_event

    def failing_once(db, event):
        def broken_commit():
            raise OperationalError("COMMIT", {}, Exception("injected: database unavailable"))

        db.commit = broken_commit
        try:
            return real_handle_event(db, event)
        finally:
            del db.commit

    def deliver(client, spec: Spec, d: Delivery) -> None:
        etype, pstatus = spec.events[d.event_index]
        event = {"id": f"evt_{run_tag}_{spec.index}_{d.event_index}", "type": etype,
                 "data": {"object": {"id": spec.session_id, "payment_status": pstatus,
                                     "metadata": {"order_id": str(spec.order_id)}}}}
        body = json.dumps(event).encode()
        headers = {"Stripe-Signature": sign_payload(body, WEBHOOK_SECRET), "Content-Type": "application/json"}
        if d.fail_500:
            order_router.handle_event = failing_once
            faults["webhook_500_injected"] += 1
        try:
            r = client.post("/stripe/webhook", content=body, headers=headers)
        finally:
            order_router.handle_event = real_handle_event
        if r.status_code != 200:
            seen[f"webhook_http_{r.status_code}"] += 1
            return
        outcome = r.json()["outcome"]
        seen[f"webhook_{outcome}"] += 1
        if outcome == "paid":
            paid_via[str(spec.order_id)] = "webhook_retry" if d.is_retry else "webhook"

    # -- checkout through the real endpoint -----------------------------------------------------
    order_ids: list[uuid.UUID] = []
    heap: list = []
    seq = itertools.count()

    def checkout(client, spec: Spec, product_ids: list[uuid.UUID]) -> None:
        sub = f"{run_tag}-{spec.index}"
        owner = user_key(ISSUER, sub)
        carts[owner] = {Line(product_ids[pi], None).line_id: qty for pi, qty in spec.lines}
        headers = {"Authorization": f"Bearer {sub}", "Idempotency-Key": f"chk-{run_tag}-{spec.index}"}
        r = client.post("/checkout", json={}, headers=headers)
        if r.status_code != 201:
            raise RuntimeError(f"checkout failed: {r.status_code} {r.text}")
        spec.order_id = uuid.UUID(r.json()["order_id"])
        if spec.double_click:
            again = client.post("/checkout", json={}, headers=headers)
            seen["double_click_same_order" if again.json()["order_id"] == str(spec.order_id) else "double_click_new_order"] += 1
        with SessionLocal() as s:
            s.execute(update(Order).where(Order.id == spec.order_id).values(created_at=clock.now()))
            s.commit()
            spec.session_id = s.scalar(select(Order.payment_session_id).where(Order.id == spec.order_id))
        ledger.plan(spec.session_id, spec)
        order_ids.append(spec.order_id)
        if spec.permanent_reject:
            permanent_ids.add(spec.order_id)
        for d in spec.deliveries:
            heapq.heappush(heap, (d.at, next(seq), "webhook", (spec, d)))
        faults["webhook_lost"] += spec.lost_events
        faults["webhook_duplicate"] += sum(1 for d in spec.deliveries if d.is_duplicate)

    # -- the loop -------------------------------------------------------------------------------
    product_ids: list[uuid.UUID] = []
    reconcile_totals: Counter = Counter()
    wall_start = time.monotonic()
    settled = False
    try:
        with TestClient(app) as client:
            with SessionLocal() as s:
                for k, (name, price) in enumerate([("Tee", 2500), ("Hoodie", 4800), ("Mug", 1800),
                                                   ("Tote", 2200), ("Poster", 1500), ("Cap", 2000)]):
                    product = Product(name=f"{run_tag} {name}", price_cents=price, status="ACTIVE")
                    s.add(product)
                    s.flush()
                    product_ids.append(product.id)
                s.commit()
            for spec in specs:
                heapq.heappush(heap, (spec.t_create, next(seq), "checkout", spec))
            last_event_at = 0.0
            next_reconcile = P["reconcile_every"]
            next_idle_check = 0.0
            last_sent = 0
            dirty = True
            while True:
                clock.advance(P["tick"])
                t = clock.mono()
                while heap and heap[0][0] <= t:
                    at, _, kind, payload = heapq.heappop(heap)
                    last_event_at = max(last_event_at, at)
                    if kind == "checkout":
                        checkout(client, payload, product_ids)
                    else:
                        deliver(client, *payload)
                    dirty = True
                if dirty:
                    s = SessionLocal()
                    original_commit = s.commit

                    def guarded_commit(original=original_commit):
                        if FaultyPublishQueue.armed:
                            FaultyPublishQueue.armed = False
                            faults["publisher_crash_after_send"] += 1
                            raise RuntimeError("publisher crashed after sending, before marking the rows")
                        original()

                    s.commit = guarded_commit
                    try:
                        published = service.publish_outbox(s, publish_queues, batch=100)
                        dirty = published >= 100
                    except RuntimeError:
                        s.rollback()
                    finally:
                        s.close()
                for _ in range(args.fulfillment_workers):
                    worker_step(pay_q, fulfill_handler)
                worker_step(note_q, notify_handler)
                if mode != "at_most_once" and t >= next_reconcile:
                    with SessionLocal() as s:
                        last_reconcile = service.reconcile(
                            s, ledger, pending_after=timedelta(seconds=P["pending_after"]),
                            paid_after=timedelta(seconds=P["paid_after"]))
                    reconcile_totals.update({k: v for k, v in last_reconcile.items() if k != "needs_attention"})
                    reconcile_totals["needs_attention_at_end"] = last_reconcile["needs_attention"]
                    next_reconcile += P["reconcile_every"]
                    dirty = True
                if seen["fulfill_sent"] != last_sent:  # a fulfilled order wrote a notification row
                    last_sent = seen["fulfill_sent"]
                    dirty = True
                if not heap and t > last_event_at + P["settle"] and t >= next_idle_check:
                    next_idle_check = t + (30 if not clock.real else 2)
                    with SessionLocal() as s:
                        unpublished = s.scalar(select(func.count()).select_from(OutboxEvent).where(
                            OutboxEvent.published_at.is_(None), OutboxEvent.order_id.in_(order_ids)))
                    queues_idle = all(q.approximate_counts() == (0, 0) for q in (pay_q, note_q))
                    if not unpublished and queues_idle:
                        settled = True
                        break
                    dirty = dirty or bool(unpublished)
                if not heap and t > last_event_at + P["max_drain"]:
                    break

            # -- measure ---------------------------------------------------------------------
            with SessionLocal() as s:
                rows = {r.id: r for r in s.execute(select(Order.id, Order.status, Order.paid_at, Order.sent_to_pod_at)
                                                   .where(Order.id.in_(order_ids))).all()}
                pod_counts = dict(s.execute(select(MockPodOrder.order_id, func.count())
                                            .where(MockPodOrder.order_id.in_(order_ids))
                                            .group_by(MockPodOrder.order_id)).all())
                reconcile_events = s.scalar(select(func.count()).select_from(ProcessedEvent).where(
                    ProcessedEvent.event_id.like(f"reconcile-cs_sim_{run_tag}%")))
            if args.queues == "memory":
                dlq_bodies = list(pay_q.dead_letters)
                note_dlq_count = len(note_q.dead_letters)
            else:
                dlq_bodies = []
                for _ in range(50):
                    batch = pay_dlq.receive(10) if pay_dlq else []
                    if not batch:
                        break
                    for m in batch:
                        dlq_bodies.append(m.body)
                        pay_dlq.delete(m.receipt)
                note_dlq_count = note_dlq.approximate_counts()[0] if note_dlq else 0
    finally:
        service._now = real_now
        app.dependency_overrides.clear()

    emails = Counter(email.sent)
    paid = [sp for sp in specs if sp.kind in PAYING]
    processable = [sp for sp in paid if not sp.permanent_reject]

    def processed_ok(sp: Spec) -> bool:
        row = rows.get(sp.order_id)
        return (row is not None and row.status == "SENT_TO_POD" and pod_counts.get(sp.order_id, 0) == 1
                and emails[(str(sp.order_id), "order_sent")] >= 1)

    ok = [sp for sp in paid if processed_ok(sp)]
    expected_status = {"abandoned": "EXPIRED", "async_failed": "PAYMENT_FAILED"}
    parked_ids = {b.get("order_id") for b in dlq_bodies}

    def workflow_correct(sp: Spec) -> bool:
        """Every checkout has one right ending: printed once and notified; parked for a human
        if the provider refused it; EXPIRED or PAYMENT_FAILED if nobody paid."""
        if sp.kind in PAYING and not sp.permanent_reject:
            return processed_ok(sp)
        if sp.kind in PAYING:
            return str(sp.order_id) in parked_ids and pod_counts.get(sp.order_id, 0) == 0
        return rows[sp.order_id].status == expected_status[sp.kind]

    correct = sum(1 for sp in specs if workflow_correct(sp))
    latencies = [(r.sent_to_pod_at - r.paid_at).total_seconds() for r in rows.values()
                 if r.status == "SENT_TO_POD" and r.paid_at and r.sent_to_pod_at]
    first_pass = [sp for sp in ok
                  if per_order[str(sp.order_id)]["fulfill_calls"] == 1
                  and not per_order[str(sp.order_id)]["pod_retries"]
                  and paid_via.get(str(sp.order_id)) == "webhook"]

    result = {
        "mode": mode,
        "queues": queue_label,
        "database": "PostgreSQL (DATABASE_URL, name ends in _sim/_test)",
        "clock": "real time, compressed timeline" if clock.real else "virtual time (realistic timeline)",
        "checkouts": len(specs),
        "paid_orders": len(paid),
        "processable_paid_orders": len(processable),
        "processed_successfully": len(ok),
        "workflows_with_correct_outcome_pct": round(100 * correct / max(1, len(specs)), 2),
        "success_rate_of_paid_pct": round(100 * len(ok) / max(1, len(paid)), 2),
        "success_rate_of_processable_pct": round(100 * len(ok) / max(1, len(processable)), 2),
        "first_pass_without_any_recovery_pct": round(100 * len(first_pass) / max(1, len(processable)), 2),
        "permanently_rejected_paid_orders": len(paid) - len(processable),
        "parked_in_dlq_orders": len(parked_ids & {str(sp.order_id) for sp in paid if sp.permanent_reject}),
        "dlq_messages_payment": len(dlq_bodies),
        "dlq_messages_notification": note_dlq_count,
        "lost_paid_orders": sum(1 for sp in processable if not processed_ok(sp)
                                and pod_counts.get(sp.order_id, 0) <= 1),
        "duplicate_print_orders": sum(max(0, c - 1) for c in pod_counts.values()),
        "orders_printed_more_than_once": sum(1 for c in pod_counts.values() if c > 1),
        "duplicate_emails": sum(max(0, c - 1) for c in emails.values()),
        "payments_not_recorded": sum(1 for sp in paid if rows[sp.order_id].status not in ("PAID", "SENT_TO_POD")),
        "unpaid_orders_fulfilled": sum(1 for sp in specs if sp.kind not in PAYING
                                       and rows[sp.order_id].status in ("PAID", "SENT_TO_POD")),
        "terminal_state_mismatches": sum(1 for sp in specs if sp.kind in expected_status
                                         and rows[sp.order_id].status != expected_status[sp.kind]),
        "paid_to_provider_seconds": {"p50": percentile(latencies, 0.50), "p95": percentile(latencies, 0.95),
                                     "p99": percentile(latencies, 0.99), "max": percentile(latencies, 1.0)},
        "recovered": {
            "payments_recovered_by_reconcile": reconcile_events,
            "paid_after_webhook_500_retry": sum(1 for v in paid_via.values() if v == "webhook_retry"),
            "orders_needing_provider_retry": sum(1 for v in per_order.values() if v["pod_retries"]),
            "orders_redelivered_by_queue": sum(1 for v in per_order.values() if v["fulfill_calls"] > 1),
            "reconcile": dict(reconcile_totals),
        },
        "duplicates_absorbed": {
            "webhook_duplicate_event": seen["webhook_duplicate_event"],
            "webhook_already_handled": seen["webhook_already_handled"],
            "double_click_same_order": seen["double_click_same_order"],
            "fulfill_duplicate": seen["fulfill_duplicate"],
            "provider_deduplicated": pod.deduplicated,
            "notify_duplicate": seen["notify_duplicate"],
        },
        "faults_injected": {
            **dict(faults),
            "queue_duplicate_delivered": getattr(pay_q, "duplicates_delivered", 0) + getattr(note_q, "duplicates_delivered", 0),
            "provider_transient": pod.transient_errors,
            "provider_timeout_after_accept": pod.ambiguous_timeouts,
            "provider_permanent_orders": len(paid) - len(processable),
        },
        "webhook_outcomes": {k.removeprefix("webhook_"): v for k, v in seen.items() if k.startswith("webhook_")},
        "settled": settled,
        "virtual_seconds": round(clock.mono(), 1),
        "wall_seconds": round(time.monotonic() - wall_start, 1),
    }

    if not args.keep:
        with SessionLocal() as s:
            ids = list(order_ids)
            for model, column in ((OutboxEvent, OutboxEvent.order_id), (NotificationSent, NotificationSent.order_id),
                                  (MockPodOrder, MockPodOrder.order_id), (OrderItem, OrderItem.order_id)):
                s.execute(delete(model).where(column.in_(ids)))
            s.execute(delete(Order).where(Order.id.in_(ids)))
            s.execute(delete(ProcessedEvent).where(ProcessedEvent.event_id.like(f"evt_{run_tag}%")))
            s.execute(delete(ProcessedEvent).where(ProcessedEvent.event_id.like(f"reconcile%cs_sim_{run_tag}%")))
            s.execute(delete(Product).where(Product.id.in_(product_ids)))
            s.commit()
        if args.queues == "sqs" and created_queue_urls:
            for url in created_queue_urls:
                sqs.delete_queue(QueueUrl=url)
    return result


def print_table(results: dict[str, dict]) -> None:
    rows = [
        ("checkouts", "checkouts"), ("paid orders", "paid_orders"),
        ("processed successfully", "processed_successfully"),
        ("checkouts with correct outcome (%)", "workflows_with_correct_outcome_pct"),
        ("success rate (of paid)", "success_rate_of_paid_pct"),
        ("success rate (of processable)", "success_rate_of_processable_pct"),
        ("first pass, no recovery needed", "first_pass_without_any_recovery_pct"),
        ("parked in DLQ (provider rejected)", "parked_in_dlq_orders"),
        ("lost paid orders", "lost_paid_orders"),
        ("duplicate print orders", "duplicate_print_orders"),
        ("duplicate e-mails", "duplicate_emails"),
        ("payments not recorded", "payments_not_recorded"),
        ("unpaid orders fulfilled", "unpaid_orders_fulfilled"),
    ]
    modes = list(results)
    print("\n" + f"{'':36}" + "".join(f"{m:>16}" for m in modes))
    for label, key in rows:
        print(f"{label:36}" + "".join(f"{results[m][key]!s:>16}" for m in modes))
    lat = [results[m]["paid_to_provider_seconds"]["p95"] for m in modes]
    print(f"{'p95 paid -> provider (s)':36}" + "".join(f"{v!s:>16}" for v in lat))


def main() -> None:
    args = parse_args()
    check_database_url(args.database_url)
    os.environ["DATABASE_URL"] = args.database_url
    os.environ.setdefault("PRODUCT_CACHE_ENABLED", "false")
    logging.getLogger("productservice.orders").setLevel(logging.WARNING)
    P = PROFILES["realtime" if args.queues == "sqs" else "virtual"]
    modes = ["hardened", "at_most_once", "no_idempotency"] if args.compare else [args.mode]
    results = {}
    for mode in modes:
        print(f"running {mode} ...", flush=True)
        results[mode] = run(mode, args, P)
    print_table(results)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "label": ("LOCAL SIMULATION - real FastAPI app and PostgreSQL; simulated Stripe, print provider and "
                      "e-mail; " + results[modes[0]]["queues"]),
            "python": platform.python_version(),
            "seed": args.seed,
            "fault_rates": {k: getattr(args, k) for k in (
                "webhook_duplicate", "webhook_lost", "webhook_500", "reorder", "double_click", "queue_duplicate",
                "publisher_crash", "pod_transient", "pod_ambiguous", "pod_permanent", "worker_crash", "email_fail")},
            "timeline_seconds": P,
            "results": results,
        }
        args.json.write_text(json.dumps(payload, indent=2, default=str))
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
