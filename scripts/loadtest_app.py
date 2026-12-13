"""The ProductService app for load tests only: cart routes without Cognito (SDE-02).

The cart needs a signed-in user.  A load test cannot create real Cognito users, so this
wrapper serves the unchanged application with the two auth dependencies replaced: the
caller names itself in an ``X-Loadtest-User`` header.  Everything else — routes, stores,
cache, database access — is the production code path.

Refuses to start unless LOADTEST_MODE=1 and the database name ends in ``_loadtest``, so it
cannot be pointed at a real database by mistake.  Production never imports this module
(the image's CMD serves ``app.main:app``).

    LOADTEST_MODE=1 DATABASE_URL=.../products_loadtest uvicorn scripts.loadtest_app:app --port 8081
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from fastapi import Request

if os.getenv("LOADTEST_MODE") != "1":
    raise RuntimeError("scripts.loadtest_app is for load tests only (set LOADTEST_MODE=1)")
if not urlsplit(os.getenv("DATABASE_URL", "")).path.rstrip("/").endswith("_loadtest"):
    raise RuntimeError("scripts.loadtest_app needs a DATABASE_URL whose database name ends in _loadtest")

from app.auth import Identity, bearer_token, current_identity  # noqa: E402
from app.main import app  # noqa: E402


def _loadtest_identity(request: Request) -> Identity:
    user = (request.headers.get("x-loadtest-user") or "anonymous")[:64]
    return Identity(issuer="loadtest", sub=user, username=user)


app.dependency_overrides[current_identity] = _loadtest_identity
app.dependency_overrides[bearer_token] = lambda: "loadtest"
