# Load tests on AWS (SDE-01, SDE-02, SDE-04, SDE-06)

All numbers below were measured on AWS on 2026-12-13; raw results are in `docs/results/`.

## SDE-01 — list-query indexes and pool sizing (`docs/results/sde01-db-optimizations-aws.json`)

One Fargate task (2 vCPU) runs two API containers from the same image — one per variant — and the load
generator on localhost, so the network is out of the picture; both read the same 50,000-product database
on the RDS instance (db.t3.micro), product cache off.  50 virtual users, 90 s measured, two rounds,
alternating.

| | p95 (ms) | p50 (ms) | requests/s |
|---|---|---|---|
| baseline (no list indexes, pool 5+10) | 562 / 576 | 394 / 395 | 130.7 / 129.9 |
| optimized (`ix_products_status_created_at`, `ix_products_created_at`, pool 10+20) | 270 / 253 | 153 / 148 | 303.9 / 313.7 |

**P95 −54 %** (569 → 262 ms), throughput +137 %.  `EXPLAIN ANALYZE`: list 7.2 ms (seq scan + top-N sort)
→ 0.09 ms (index scan); count 6.5 ms → 3.4 ms (index-only scan).  Request validation
(`limit` 1-200, `offset` ≥ 0, typed path ids) bounds every query.

## SDE-02 — Redis cart and product cache vs PostgreSQL (`docs/results/sde02-cart-backends-aws.json`)

Same harness as SDE-01: one Fargate task, two API containers from image 97568db (`scripts/loadtest_app.py`),
the shopper mix of `loadtest/loadgen.py --mix shop` (35 % list, 25 % detail, 15 % add, 15 % view cart,
10 % change quantity), 50 shoppers, 90 s measured, two rounds.

| | PostgreSQL cart, no cache | Redis cart + product cache |
|---|---|---|
| DB statements per request (pg_stat_statements) | 6.68 | **1.35** (−80 %) |
| DB transactions per request | 3.31 | 0.80 (−76 %) |
| cart operations p95 / p50 | 420 / 252 ms | **225 / 147 ms** (−46 % / −42 %) |
| add to cart p95 | 474 ms | 248 ms |
| throughput | 270 rps | 460 rps |

The PostgreSQL baseline is `PostgresCartStore` (`CART_BACKEND=postgres`): one row per line, a per-owner
advisory lock where Redis runs a Lua script, a sliding `expires_at` where Redis has a TTL.

## SDE-04 / SDE-06 — the deployed service behind the ALB (`docs/results/sde04-06-alb-loadtest-aws.json`)

A separate Fargate task drives `https://api.shupu.me` with a step load (5 → 80 concurrent users,
60 s each).  CloudWatch (ECS, ALB, RDS) over the same windows:

| concurrent users | 0.25 vCPU · 1 worker: rps / p95 | 0.5 vCPU · 2 workers: rps / p95 |
|---|---|---|
| 5 | 128.6 / 89 ms | 241.2 / 76 ms |
| 10 | 135.2 / 101 ms | 254.2 / 84 ms |
| 20 | 141.3 / 199 ms | 267.2 / 107 ms |
| 40 | 128.7 / 502 ms | 273.2 / 207 ms |
| 80 | 135.0 / 805 ms | 265.0 / 482 ms |

Bottleneck: the API container's CPU (ECS CPU ≈ 100 % at every step, RDS ≈ 4 %, no 5xx); the bimodal
latency at 5 users (p50 9.7 ms, p95 89 ms) is CPU-quota throttling of the 0.25 vCPU task.  Doubling the
CPU and running two workers raised saturation throughput **+93 %** (141 → 273 rps) and held **40
concurrent requests at p95 207 ms**.  Production was returned to 0.25 vCPU after the test (cost);
`ApiCpu`, `ApiMemory`, `WebConcurrency` and `DesiredCount` are stack parameters.

## How to rerun

```
# SDE-01: task definition productservice-loadtest-db (seed -> baseline -> optimized, two rounds)
# SDE-04/06: task definition productservice-loadtest-alb with LABEL / STEPS / DURATION env
python loadtest/loadgen.py --base-url https://api.shupu.me --vus 40 --duration 60 --ramp 10
```
