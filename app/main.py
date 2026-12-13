"""Product Service - FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import models  # noqa: F401  (registers the Product model on Base)
from app.orders import models as order_models  # noqa: F401  (registers order tables on Base)
from app.auth import KeysUnavailable, TokenInvalid
from app.cache import ProductCache, get_cache
from app.cart.router import CartError
from app.cart.router import router as cart_router
from app.cart.store import CartUnavailable
from app.config import APP_VERSION, CORS_ALLOW_ORIGINS, GIT_SHA
from app.db import Base, engine, ensure_indexes
from app.orders.router import router as orders_router
from app.orders.service import OrderError
from app.routers import products


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Create tables that do not exist yet. Good enough for this assignment;
    # a production service would use Alembic migrations instead.
    Base.metadata.create_all(bind=engine)
    ensure_indexes()
    yield


app = FastAPI(
    title="Product Service",
    version=APP_VERSION,
    description="Product catalog, Redis cart, checkout and orders for the AI Product project.",
    lifespan=lifespan,
)

# The catalog is public; the cart sends a bearer token in the Authorization header.
# No cookies are involved, so credentials stay off.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization", "Idempotency-Key"],
    expose_headers=["X-Cache", "Retry-After"],
    max_age=600,
)

app.include_router(products.router)
app.include_router(cart_router)
app.include_router(orders_router)


def _error(status_code: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code, "message": message}, headers=headers)


@app.exception_handler(CartError)
async def cart_error_handler(_: Request, exc: CartError) -> JSONResponse:
    return _error(exc.status_code, exc.code, exc.message, exc.headers)


@app.exception_handler(OrderError)
async def order_error_handler(_: Request, exc: OrderError) -> JSONResponse:
    return _error(exc.status_code, exc.code, exc.message, exc.headers)


@app.exception_handler(TokenInvalid)
async def token_error_handler(_: Request, exc: TokenInvalid) -> JSONResponse:
    return _error(401, "UNAUTHENTICATED", "A valid access token is required.", {"WWW-Authenticate": "Bearer"})


@app.exception_handler(KeysUnavailable)
async def keys_error_handler(_: Request, exc: KeysUnavailable) -> JSONResponse:
    return _error(503, "AUTH_UNAVAILABLE", "Sign-in cannot be verified right now.", {"Retry-After": "5"})


@app.exception_handler(CartUnavailable)
async def cart_unavailable_handler(_: Request, exc: CartUnavailable) -> JSONResponse:
    # The cart lives only in Redis, so unlike the product cache there is nothing to fall back to.
    return _error(503, "CART_UNAVAILABLE", "The cart is temporarily unavailable. Please try again.", {"Retry-After": "5"})


@app.get("/", tags=["meta"])
def root() -> dict[str, str]:
    return {"service": "product-service", "docs": "/docs"}


@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    """Used by the ALB target group health check. Process liveness only."""
    return {"status": "ok"}


@app.get("/cache/stats", tags=["meta"])
def cache_stats(cache: ProductCache = Depends(get_cache)) -> dict[str, object]:
    """Per-process cache counters (hits, misses, db_loads, lock_waits, bypass, redis_errors).

    Used to show that the cache works: e.g. 50 concurrent reads of a cold key -> db_loads +1.
    Contains no product data and no connection details.
    """
    return cache.stats()


@app.get("/version", tags=["meta"])
def version() -> dict[str, str]:
    """Which build is running. Used to confirm an automatic deploy landed."""
    return {"service": "product-service", "version": APP_VERSION, "git_sha": GIT_SHA}
