#!/usr/bin/env python
"""Seed a throwaway catalog database for load tests (SDE-01 / SDE-04 / SDE-06).

    ADMIN_DATABASE_URL=postgresql+psycopg://admin:...@host:5432/postgres \
        python scripts/loadtest_seed.py --database products_loadtest --products 50000

* creates the database if it does not exist (needs an admin URL), never touches others;
* creates the tables, then inserts synthetic products (20 % ACTIVE, created over 2 years)
  until the table holds --products rows; re-running tops up instead of duplicating;
* --drop-indexes removes the list-query indexes (the "before" run of the experiment);
* --explain prints EXPLAIN ANALYZE of the list and count queries, so the plan change
  (sequential scan + sort -> index scan) is recorded with the numbers;
* refuses any database name that does not end in _loadtest.
"""

import argparse
import os
import random
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LIST_SQL = ("SELECT id, name, description, price_cents, currency, image_url, status, created_at, updated_at "
            "FROM products WHERE status = 'ACTIVE' ORDER BY created_at DESC, id LIMIT 20 OFFSET 0")
COUNT_SQL = "SELECT count(*) FROM products WHERE status = 'ACTIVE'"
WORDS = ("Classic", "Vintage", "Minimal", "Retro", "Bold", "Pastel", "Forest", "Ocean", "Sunset", "Pixel",
         "Garden", "City", "Mountain", "Neon", "Cozy", "Canvas", "Ceramic", "Cotton", "Organic", "Studio")
KINDS = ("Tee", "Hoodie", "Mug", "Tote", "Cap", "Poster", "Sticker", "Notebook")


def with_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--database", default="products_loadtest")
    p.add_argument("--products", type=int, default=50000)
    p.add_argument("--active-share", type=float, default=0.2)
    p.add_argument("--drop-indexes", action="store_true")
    p.add_argument("--explain", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()
    if not args.database.endswith("_loadtest"):
        sys.exit("refusing: the database name must end in _loadtest")
    admin = os.environ.get("ADMIN_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not admin:
        sys.exit("set ADMIN_DATABASE_URL")

    import psycopg

    plain = admin.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(with_database(plain, "postgres"), autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (args.database,)).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{args.database}"')
            print(f"created database {args.database}", flush=True)

    target = with_database(admin, args.database)
    os.environ["DATABASE_URL"] = target
    from app.db import Base, engine  # noqa: E402  (after DATABASE_URL is set)
    from app import models  # noqa: F401,E402

    Base.metadata.create_all(bind=engine)
    rng = random.Random(args.seed)
    now = datetime.now(timezone.utc)
    with psycopg.connect(with_database(plain, args.database)) as conn:
        have = conn.execute("SELECT count(*) FROM products").fetchone()[0]
        missing = max(0, args.products - have)
        started = time.time()
        with conn.cursor() as cur:
            with cur.copy("COPY products (id, name, description, price_cents, currency, image_url, status, created_at, updated_at) FROM STDIN") as copy:
                for _ in range(missing):
                    created = now - timedelta(seconds=rng.randint(0, 2 * 365 * 24 * 3600))
                    name = f"{rng.choice(WORDS)} {rng.choice(WORDS)} {rng.choice(KINDS)}"
                    copy.write_row((uuid.uuid4(), name, f"{name}: synthetic load-test catalog item.", rng.randint(800, 6500), "USD",
                                    None, "ACTIVE" if rng.random() < args.active_share else "INACTIVE", created, created))
        conn.commit()
        print(f"products: {have} -> {have + missing} (+{missing} in {time.time() - started:.1f}s)", flush=True)
        if args.drop_indexes:
            conn.execute("DROP INDEX IF EXISTS ix_products_status_created_at")
            conn.execute("DROP INDEX IF EXISTS ix_products_created_at")
            conn.commit()
            print("dropped list-query indexes (baseline)", flush=True)
        conn.execute("ANALYZE products")
        conn.commit()
        if args.explain:
            for label, sql in (("list", LIST_SQL), ("count", COUNT_SQL)):
                plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " + sql).fetchall()
                print(f"--- EXPLAIN {label} ---", flush=True)
                for (line,) in plan:
                    print(line, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
