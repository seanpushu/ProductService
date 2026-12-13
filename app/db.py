"""Database connection setup.

DATABASE_URL decides which PostgreSQL we talk to:
- local:  postgresql+psycopg://postgres:postgres@localhost:5432/products
- AWS:    postgresql+psycopg://<user>:<password>@<rds-endpoint>:5432/products
The application code is identical in both cases.
"""

import os
from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/products",
)

# pool_pre_ping: check the connection is alive before using it, so a restarted
# database does not surface as a confusing error on the first request.
# Pool size (load tests, Session 16): SQLAlchemy's default of 5 + 10 overflow makes the
# request threads queue for a connection under concurrent load; 10 + 20 stays well under
# the RDS connection limit for the three services.
_POOL = {}
if DATABASE_URL.startswith("postgresql"):
    _POOL = {
        "pool_size": int(os.getenv("DB_POOL_SIZE", "10")),
        "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "20")),
        "pool_timeout": float(os.getenv("DB_POOL_TIMEOUT", "10")),
    }
engine = create_engine(DATABASE_URL, pool_pre_ping=True, **_POOL)

# Indexes that match the list query (filter on status, newest first, id as tie-breaker),
# so a page is an index range scan instead of a full scan plus sort, and the count is an
# index-only scan.  create_all() only builds them for new tables; this DDL also covers the
# existing production table.  IF NOT EXISTS makes it safe on every start.
INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS ix_products_status_created_at ON products (status, created_at DESC, id)",
    "CREATE INDEX IF NOT EXISTS ix_products_created_at ON products (created_at DESC, id)",
)


def ensure_indexes() -> None:
    if os.getenv("DB_CREATE_INDEXES", "true").lower() == "false":
        return
    with engine.begin() as conn:
        for ddl in INDEX_DDL:
            conn.exec_driver_sql(ddl)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    """Parent class for all ORM models."""


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: one database session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
