#!/usr/bin/env python
"""Snapshot PostgreSQL activity counters of one database, for "database load" in load tests (SDE-02).

    DATABASE_URL=.../products_loadtest python scripts/loadtest_dbstats.py --label before-start

Prints ``DBSTATS {json}``: transactions (pg_stat_database), rows read/written, and — when the
pg_stat_statements extension is available — the number of statements executed in this
database.  Two snapshots around a load phase give that phase's database work; divided by the
requests the phase served, the database load per request.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, text  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--label", required=True)
    args = p.parse_args()
    url = os.environ["DATABASE_URL"]
    engine = create_engine(url, pool_pre_ping=True)
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT datname, xact_commit, xact_rollback, tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted, blks_hit, blks_read "
            "FROM pg_stat_database WHERE datname = current_database()"
        )).mappings().one()
        stats = {k: (int(v) if k != "datname" else v) for k, v in row.items()}
        statements = None
        try:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_stat_statements"))
            conn.commit()
            statements = int(conn.execute(text(
                "SELECT coalesce(sum(calls), 0) FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())"
            )).scalar_one())
        except Exception as exc:  # noqa: BLE001 - extension not preloaded or not permitted
            conn.rollback()
            stats["statements_error"] = type(exc).__name__
        stats["statements"] = statements
    print("DBSTATS " + json.dumps({"label": args.label, "at": time.time(), **stats}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
