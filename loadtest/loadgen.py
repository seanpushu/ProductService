#!/usr/bin/env python
"""Closed-loop HTTP load generator (standard library only).

Each virtual user is a thread with its own keep-alive connection that sends the next
request as soon as the previous one returns, like k6's VUs.  After a linear ramp-up
the steady phase is measured; the ramp is not.

    python loadtest/loadgen.py --base-url https://api.shupu.me --vus 100 --duration 120

Mix: 70 % list pages (limit 20, one of the first 5 pages), 30 % product detail (ids from
one list call at start).  Prints one line:  LOADTEST_SUMMARY {...json...}
"""

import argparse
import http.client
import json
import random
import statistics
import threading
import time
from urllib.parse import urlsplit


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 2)


class Client:
    def __init__(self, base: str, timeout: float) -> None:
        parts = urlsplit(base)
        self.https = parts.scheme == "https"
        self.host = parts.hostname
        self.port = parts.port or (443 if self.https else 80)
        self.timeout = timeout
        self.conn = None

    def _connect(self):
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        self.conn = cls(self.host, self.port, timeout=self.timeout)

    def get(self, path: str) -> tuple[int, bytes]:
        return self.request("GET", path)

    def request(self, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, bytes]:
        sent = {"Accept": "application/json", "User-Agent": "govalley-loadgen", **(headers or {})}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        for attempt in (1, 2):  # one reconnect if the server closed an idle keep-alive connection
            if self.conn is None:
                self._connect()
            try:
                self.conn.request(method, path, body=payload, headers=sent)
                response = self.conn.getresponse()
                return response.status, response.read()
            except (http.client.HTTPException, OSError):
                self.conn.close()
                self.conn = None
                if attempt == 2:
                    raise
        raise RuntimeError("unreachable")


KINDS = ("list", "detail", "cart_add", "cart_get", "cart_update", "cart")
CART_KINDS = ("cart_add", "cart_get", "cart_update")


def shop_step(rng: random.Random, picks: list[str], quantities: dict[str, int]):
    """One request of a shopper: 35 % list, 25 % detail, 15 % add, 15 % view cart, 10 % change a quantity.

    Quantities are tracked client-side so the run never hits the per-line limit (no 409s)."""
    r = rng.random()
    if r < 0.35:
        return "list", "GET", f"/products?limit=20&offset={rng.randrange(5) * 20}", None
    if r < 0.60:
        return "detail", "GET", f"/products/{rng.choice(picks)}", None
    if r < 0.75 or not quantities:
        product = rng.choice(picks)
        if quantities.get(product, 0) >= 8:
            quantities[product] = 1
            return "cart_update", "PATCH", f"/cart/items/{product}", {"quantity": 1}
        quantities[product] = quantities.get(product, 0) + 1
        return "cart_add", "POST", "/cart/items", {"product_id": product, "quantity": 1}
    if r < 0.90:
        return "cart_get", "GET", "/cart", None
    product = rng.choice(sorted(quantities))
    quantities[product] = rng.randint(1, 3)
    return "cart_update", "PATCH", f"/cart/items/{product}", {"quantity": quantities[product]}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", required=True)
    p.add_argument("--vus", type=int, default=50)
    p.add_argument("--duration", type=float, default=120, help="steady seconds (measured)")
    p.add_argument("--ramp", type=float, default=30, help="ramp-up seconds (not measured)")
    p.add_argument("--list-share", type=float, default=0.7)
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("--label", default="")
    p.add_argument("--mix", choices=("browse", "shop"), default="browse",
                   help="browse: list/detail only; shop: also cart add/view/update as signed-in users (needs scripts.loadtest_app)")
    args = p.parse_args()

    status, body = Client(args.base_url, args.timeout).get("/products?limit=100")
    ids = [item["id"] for item in json.loads(body)["items"]] if status == 200 else []
    t0 = time.monotonic()
    measure_from = t0 + args.ramp
    stop_at = measure_from + args.duration
    lock = threading.Lock()
    results = {"latency": [], "errors": 0, "statuses": {}, "requests": 0, "all": 0, **{k: [] for k in KINDS}}

    def user(index: int) -> None:
        rng = random.Random(index)
        time.sleep(args.ramp * index / max(1, args.vus))  # linear ramp-up
        client = Client(args.base_url, args.timeout)
        local = {"latency": [], "errors": 0, "statuses": {}, "requests": 0, "all": 0, **{k: [] for k in KINDS}}
        headers = {"X-Loadtest-User": f"lt-{args.label or 'run'}-{index}"} if args.mix == "shop" else None
        picks = [rng.choice(ids) for _ in range(5)] if ids else []  # this shopper's five products
        quantities: dict[str, int] = {}
        while True:
            now = time.monotonic()
            if now >= stop_at:
                break
            method, body = "GET", None
            if args.mix == "shop" and ids:
                kind, method, path, body = shop_step(rng, picks, quantities)
            elif rng.random() < args.list_share or not ids:
                kind, path = "list", f"/products?limit=20&offset={rng.randrange(5) * 20}"
            else:
                kind, path = "detail", f"/products/{rng.choice(ids)}"
            started = time.perf_counter()
            try:
                code, _ = client.request(method, path, body=body, headers=headers)
            except Exception:  # noqa: BLE001 - counted as an error
                code = 0
            elapsed = (time.perf_counter() - started) * 1000
            local["all"] += 1
            if now >= measure_from:
                local["requests"] += 1
                local["statuses"][code] = local["statuses"].get(code, 0) + 1
                if code != 200:
                    local["errors"] += 1
                else:
                    local["latency"].append(elapsed)
                    local[kind].append(elapsed)
                    if kind in CART_KINDS:
                        local["cart"].append(elapsed)
        with lock:
            for key in ("latency", *KINDS):
                results[key].extend(local[key])
            results["errors"] += local["errors"]
            results["requests"] += local["requests"]
            results["all"] += local["all"]
            for code, n in local["statuses"].items():
                results["statuses"][str(code)] = results["statuses"].get(str(code), 0) + n

    threads = [threading.Thread(target=user, args=(i,), daemon=True) for i in range(args.vus)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    def stats(values):
        return {"count": len(values), "avg": round(statistics.mean(values), 2) if values else None,
                "p50": percentile(values, 0.50), "p90": percentile(values, 0.90), "p95": percentile(values, 0.95),
                "p99": percentile(values, 0.99), "max": round(max(values), 2) if values else None}

    summary = {
        "label": args.label, "base_url": args.base_url, "vus": args.vus, "steady_seconds": args.duration,
        "requests": results["requests"], "rps": round(results["requests"] / args.duration, 1),
        "error_rate": round(results["errors"] / max(1, results["requests"]), 4), "statuses": results["statuses"],
        "requests_including_ramp": results["all"], "mix": args.mix, "latency_ms": stats(results["latency"]),
        **{f"{k}_ms": stats(results[k]) for k in KINDS if results[k] or k in ("list", "detail")},
    }
    print("LOADTEST_SUMMARY " + json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
