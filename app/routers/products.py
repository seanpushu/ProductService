"""Product Service endpoints.

POST   /products        create
GET    /products        list (ACTIVE only by default)          cached, X-Cache header
GET    /products/{id}   read one                                cached, X-Cache header
PUT    /products/{id}   update fields / re-list                 commit, then invalidate
DELETE /products/{id}   take off the shelf (soft delete -> status INACTIVE)  commit, then invalidate

The read endpoints go through app/cache.py (cache-aside on Redis).  They return the
JSON text straight from the cache, so a hit never touches the database or re-serialises
the model; response_model still documents the shape in /docs.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.cache import ProductCache, get_cache
from app.db import get_db
from app.models import Product
from app.schemas import ProductCreate, ProductList, ProductOut, ProductUpdate

router = APIRouter(prefix="/products", tags=["products"])


def _get_or_404(db: Session, product_id: uuid.UUID) -> Product:
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


def _json(body: str, cache_status: str, status_code: int = 200) -> Response:
    return Response(
        content=body,
        status_code=status_code,
        media_type="application/json",
        headers={"X-Cache": cache_status},
    )


@router.post("", response_model=ProductOut, status_code=status.HTTP_201_CREATED)
def create_product(
    payload: ProductCreate,
    db: Session = Depends(get_db),
    cache: ProductCache = Depends(get_cache),
) -> Product:
    product = Product(**payload.model_dump())
    db.add(product)
    db.commit()
    db.refresh(product)
    # Commit first, then invalidate: the new product must appear in every list page.
    cache.invalidate(product.id)
    return product


@router.get("", response_model=ProductList)
def list_products(
    include_inactive: bool = Query(False, description="Also return INACTIVE products"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    cache: ProductCache = Depends(get_cache),
) -> Response:
    def load() -> str:
        stmt = select(Product)
        if not include_inactive:
            stmt = stmt.where(Product.status == "ACTIVE")
        total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        items = db.scalars(
            stmt.order_by(Product.created_at.desc(), Product.id).limit(limit).offset(offset)
        ).all()
        page = ProductList(
            items=[ProductOut.model_validate(p) for p in items], total=total, limit=limit, offset=offset
        )
        return page.model_dump_json()

    key = cache.list_key(cache.list_version(), include_inactive, limit, offset)
    result = cache.get_or_load(key, load)
    return _json(result.body or "{}", result.status)


@router.get("/{product_id}", response_model=ProductOut)
def get_product(
    product_id: uuid.UUID,
    db: Session = Depends(get_db),
    cache: ProductCache = Depends(get_cache),
) -> Response:
    def load() -> str | None:
        product = db.get(Product, product_id)
        return None if product is None else ProductOut.model_validate(product).model_dump_json()

    result = cache.get_or_load(cache.item_key(product_id), load)
    if result.body is None:
        raise HTTPException(status_code=404, detail="Product not found", headers={"X-Cache": result.status})
    return _json(result.body, result.status)


@router.put("/{product_id}", response_model=ProductOut)
def update_product(
    product_id: uuid.UUID,
    payload: ProductUpdate,
    db: Session = Depends(get_db),
    cache: ProductCache = Depends(get_cache),
) -> Product:
    product = _get_or_404(db, product_id)
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="No fields to update")
    for field, value in changes.items():
        setattr(product, field, value)
    db.commit()
    cache.invalidate(product_id)
    db.refresh(product)
    return product


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_product(
    product_id: uuid.UUID,
    db: Session = Depends(get_db),
    cache: ProductCache = Depends(get_cache),
) -> Response:
    """Take a product off the shelf. The row is kept so order history stays valid."""
    product = _get_or_404(db, product_id)
    if product.status != "INACTIVE":
        product.status = "INACTIVE"
        db.commit()
        cache.invalidate(product_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
