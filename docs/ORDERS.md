# Orders, payments and the SQS fulfillment pipeline (Session 16)

## Flow

```
Browser ── POST /checkout (Idempotency-Key) ──► ProductService API
             cart (Redis) → prices from PostgreSQL → orders + order_items (PENDING)
             → payment session (Stripe Checkout, or the simulated provider)
Stripe ──── POST /stripe/webhook (signed) ────► API
             verify signature → processed_events insert → PENDING→PAID
             → outbox row (payment-success)            ── all in ONE transaction
Worker: publisher ── outbox rows ──► SQS payment-success ──► Worker: fulfillment
                                                              → print provider (idempotency key = order id)
                                                              → PAID→SENT_TO_POD + outbox row (notification)
Worker: publisher ── outbox rows ──► SQS notification ─────► Worker: notification → e-mail (once per order+kind)
Worker: publisher, every 5 min ─────► reconcile (lost webhooks, lost messages)
Both queues: visibility timeout 60 s, long polling, redrive to a DLQ after 3 receives.
```

Code: `app/orders/` (models, payments, queues, providers, service, router, worker).
Infra: `infra/productservice-app.yml` with `OrdersEnabled=true`.

## Order states

`PENDING → PAID → SENT_TO_POD`, or `PENDING → EXPIRED` (session expired) /
`PENDING → PAYMENT_FAILED` (async payment failed). Every change is a conditional
`UPDATE … WHERE status = <expected>`; a CHECK constraint rejects unknown states.

## Where duplicates are stopped

| Duplicate | Stopped by |
|---|---|
| Double click / client retry on checkout | `UNIQUE(owner, idempotency_key)` → same order returned |
| Stripe delivers the same event twice | `processed_events` primary key, inserted in the same transaction as the state change |
| Two different "paid" events for one order | conditional `PENDING→PAID` update: only one wins |
| Publisher crashes after sending, before marking | consumers are idempotent (below), so the re-send is harmless |
| SQS delivers a message again | fulfillment checks state and uses a conditional `PAID→SENT_TO_POD` |
| Provider accepted but the response was lost | same idempotency key on the retry → provider returns the existing order |
| Worker dies after the provider accepted | message reappears after 60 s; retry carries the same idempotency key |
| E-mail sent twice | `notifications_sent(order_id, kind)` primary key |

## Retries and dead-letter queues

* Provider timeouts / 5xx: retried inside the worker with backoff 1 s, 2 s, 4 s.
* Still failing, or the worker died: the message is not deleted, SQS redelivers it after
  the visibility timeout.
* After 3 receives the message moves to the DLQ (alarm `…-dlq-not-empty`).
* Permanent rejection by the provider: never succeeds → DLQ. Reconcile re-announces a paid
  order at most 3 times in total, then reports it (`NeedsAttention` metric + alarm) instead
  of cycling it through the DLQ forever.

## Reconcile

* `PENDING` > 30 min with a payment session: ask Stripe; apply `paid` / `expired`.
* `PAID` > 10 min, never reached the provider, nothing waiting in the outbox: re-announce.

## Simulated checkout workflows

`scripts/simulate_checkouts.py` drives the production code end to end - `POST /checkout` and
signed `POST /stripe/webhook` through the real FastAPI app, real PostgreSQL, the publisher,
both workers and reconcile - and injects failures:

| Fault | Rate |
|---|---|
| Stripe delivers an event twice | 5 % of events |
| Event never arrives | 1 % |
| Our database fails mid-webhook (500, Stripe retries) | 2 % |
| Async payment events out of order | 30 % of async payments |
| Checkout submitted twice | 3 % |
| Queue delivers a message again | 5 % |
| Publisher dies after sending a batch | 1 % of batches |
| Provider timeout / 5xx before accepting | 15 % of calls |
| Provider accepts, response lost | 3 % of accepted calls |
| Provider rejects the order for good | 0.5 % of orders |
| Worker dies after the provider accepted | 2 % of attempts |
| E-mail send fails | 3 % |

Checkout mix: 88 % card, 4 % async payment that succeeds, 2 % async payment that fails,
6 % abandoned (session expires).

"Successful order processing" = a paid order reached the print provider exactly once and the
customer was notified. "Correct outcome" covers every checkout: processed (paid), parked in the
DLQ (provider refused), `EXPIRED` or `PAYMENT_FAILED` (not paid).

### Results - local simulation, 2026-12-13

Real FastAPI app + PostgreSQL 16; simulated Stripe, provider and e-mail; `MemoryQueue` with SQS
Standard semantics; virtual time. 2,000 checkouts, seed 7
(`docs/results/orders-sim-local-2000-seed7.json`). `--compare` runs two broken designs on the
same workload:

| | hardened (this code) | at-most-once | retries, no idempotency |
|---|---:|---:|---:|
| Paid orders | 1,831 | 1,831 | 1,831 |
| Processed successfully | 1,826 | 1,429 | 1,739 |
| Success rate, of paid orders | **99.73 %** | 78.04 % | 94.98 % |
| Success rate, excluding provider-rejected | **100 %** | 78.26 % | 95.24 % |
| Checkouts with the correct outcome | **100 %** | 79.85 % | 95.65 % |
| Provider-rejected orders parked in the DLQ | 5 of 5 | 0 (lost) | 5 of 5 |
| Lost paid orders | 0 | 397 | 0 |
| Duplicate print orders | 0 | 0 | 90 |
| Duplicate e-mails | 0 | 0 | 97 |
| Payments never recorded | 0 | 20 | 0 |
| Orders that needed some recovery path | 27 % | - | - |

The hardened run absorbed 98 duplicate webhooks, 64 double checkouts, 128 duplicate queue
deliveries and 97 provider-side duplicates; reconcile recovered 20 payments whose webhook never
arrived.

The SQS code path (`SqsQueue`: batching, receive counts, redrive) is covered by
`tests/test_order_queues_sqs.py` against an SQS emulator, and `--queues sqs` runs the same
workflow against real queues in real time.

## Running it

```bash
# local
DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/orders_sim \
  python scripts/simulate_checkouts.py --orders 2000 --seed 7 --compare --json out.json

# against Amazon SQS (temporary queues + DLQs, deleted afterwards)
python scripts/simulate_checkouts.py --queues sqs --create-queues --orders 1000 --json out.json
```

The script refuses databases whose name does not end in `_sim` or `_test`.

## Payments: simulated vs Stripe test mode

Without `STRIPE_SECRET_KEY` the API uses the simulated provider (`simulated_payment = true` on
the order) and the stack generates the webhook signing secret. The webhook verifies the same
`t=…,v1=HMAC-SHA256` signature either way. To use Stripe test mode, store the test secret key
and Stripe's webhook secret in Secrets Manager and pass `StripeSecretKeyArn` and
`StripeWebhookSecretArn`.


## Results on AWS (2026-12-13)

1,000 fault-injected checkouts through the real app and RDS PostgreSQL, with the **Amazon SQS queues of
the deployed stack** (redrive to DLQ after 3 receives), workers in the simulation process:
`docs/results/orders-sim-aws-sqs-1000.json`.

| Metric | Value |
|---|---|
| Paid orders processed successfully | **913 / 919 = 99.35 %** |
| Processable paid orders processed (excluding 6 permanent provider rejections) | 913 / 913 = 100 % |
| Lost paid orders / duplicate print orders / duplicate e-mails / unrecorded payments | 0 / 0 / 0 / 0 |
| Needed recovery (queue redelivery, provider retry, reconcile) | 54.9 % of paid orders |
| Paid -> print provider p95 | 57.9 s (compressed timeline: 20-60 s async payments, 8 s visibility) |

The 6 permanently rejected orders ended in the payment-success DLQ (20 messages: first delivery plus the
capped reconcile re-announcements) and were flagged `needs_attention`; the DLQ was inspected and purged
after the run.
