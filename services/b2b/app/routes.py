from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.orm import Session

from app.auth import require_seller, require_service_key
from app.db import get_db
from app.schemas import (
    ModerationEventRequest,
    OrderHoldsResponse,
    ProductCreate,
    ProductOut,
    ProductPublicPage,
    ProductServiceOut,
    ProductUpdate,
    PublicProductsBatchRequest,
    ReserveRequest,
    SKUCreate,
    SKUOut,
    SKUPublicOut,
    UnreserveRequest,
)
from app import services
from app.serializers import (
    serialize_product,
    serialize_public_short,
    serialize_service_product,
    serialize_sku,
    serialize_sku_service,
)

router = APIRouter()


def _parse_characteristic_filters(request: Request) -> dict[str, list[str]]:
    """deepObject query: ?filters[brand]=apple&filters[brand]=samsung&filters[memory]=256."""
    filters: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        if key.startswith("filters[") and key.endswith("]") and len(key) > len("filters[]"):
            filters.setdefault(key[len("filters["):-1], []).append(value)
    return filters


def service_any(x_service_key: Annotated[str | None, Header(alias="X-Service-Key")] = None) -> str:
    return require_service_key(x_service_key)


def service_b2c(x_service_key: Annotated[str | None, Header(alias="X-Service-Key")] = None) -> str:
    return require_service_key(x_service_key, {"b2c"})


def service_moderation(x_service_key: Annotated[str | None, Header(alias="X-Service-Key")] = None) -> str:
    return require_service_key(x_service_key, {"moderation"})


@router.post("/api/v1/products", status_code=201, response_model=ProductOut)
def create_product(
    payload: ProductCreate,
    seller_id: Annotated[str, Depends(require_seller)],
    db: Annotated[Session, Depends(get_db)],
):
    product = services.create_product(db, seller_id, payload)
    return serialize_product(product)


@router.get("/api/v1/products/{product_id}", response_model=ProductOut | ProductServiceOut)
def get_product(
    product_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    authorization: Annotated[str | None, Header()] = None,
    x_service_key: Annotated[str | None, Header(alias="X-Service-Key")] = None,
):
    # Seller JWT: owner check, full card. Service key: Moderation (any status) or B2C (storefront rules).
    if authorization:
        seller_id = require_seller(authorization)
        product = services.get_product_for_seller(db, seller_id, str(product_id))
        return serialize_product(product)
    service_name = require_service_key(x_service_key, {"moderation", "b2c"})
    product = services.get_product_for_service(db, service_name, str(product_id))
    return serialize_service_product(product)


@router.put("/api/v1/products/{product_id}", response_model=ProductOut)
@router.patch("/api/v1/products/{product_id}", response_model=ProductOut)
def update_product(
    product_id: UUID,
    payload: ProductUpdate,
    seller_id: Annotated[str, Depends(require_seller)],
    db: Annotated[Session, Depends(get_db)],
):
    product = services.update_product_for_seller(
        db,
        seller_id,
        str(product_id),
        title=payload.title,
        description=payload.description,
    )
    return serialize_product(product)


@router.delete("/api/v1/products/{product_id}", status_code=204)
def delete_product(
    product_id: UUID,
    seller_id: Annotated[str, Depends(require_seller)],
    db: Annotated[Session, Depends(get_db)],
):
    services.delete_product_for_seller(db, seller_id, str(product_id))
    return None


@router.post("/api/v1/skus", status_code=201, response_model=SKUOut)
def create_sku(
    payload: SKUCreate,
    seller_id: Annotated[str, Depends(require_seller)],
    db: Annotated[Session, Depends(get_db)],
):
    sku, _ = services.create_sku(db, seller_id, payload)
    return serialize_sku(sku)


@router.get("/api/v1/public/products", response_model=ProductPublicPage)
def public_products(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_any)],
    category_id: UUID | None = None,
    search: str | None = Query(None, min_length=3),
    min_price: int | None = Query(None, ge=0),
    max_price: int | None = Query(None, ge=0),
    seller_id: UUID | None = None,
    sort: Literal["price_asc", "price_desc", "created_desc", "popular"] = "created_desc",
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    ids: str | None = Query(
        None,
        description="Comma-separated product UUIDs (extension): restricts the catalog to this subset.",
    ),
):
    id_list: list[str] | None = None
    if ids is not None and ids.strip():
        id_list = [part.strip() for part in ids.split(",") if part.strip()]
    products, total = services.list_public_products(
        db,
        limit=limit,
        offset=offset,
        ids=id_list,
        category_id=str(category_id) if category_id else None,
        search=search,
        min_price=min_price,
        max_price=max_price,
        seller_id=str(seller_id) if seller_id else None,
        filters=_parse_characteristic_filters(request),
        sort=sort,
    )
    return ProductPublicPage(
        items=[serialize_public_short(p) for p in products],
        total_count=total,
        limit=limit,
        offset=offset,
    )


@router.post("/api/v1/public/products/batch", response_model=list[ProductServiceOut])
def public_products_batch(
    payload: PublicProductsBatchRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_any)],
):
    products = services.batch_public_products(db, [str(x) for x in payload.product_ids])
    return [serialize_service_product(p) for p in products]


@router.post("/api/v1/public/products/cart-batch", response_model=list[ProductServiceOut])
def public_products_cart_batch(
    payload: PublicProductsBatchRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_any)],
):
    """Cart-only enrichment: includes blocked / on-moderation / zero-stock (not catalog-visible)."""
    products = services.batch_cart_products(db, [str(x) for x in payload.product_ids])
    return [serialize_service_product(p) for p in products]


@router.get("/api/v1/public/skus/{sku_id}", response_model=SKUPublicOut)
def public_sku(
    sku_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_any)],
):
    return serialize_sku_service(services.get_public_sku(db, str(sku_id)))


@router.get("/api/v1/public/products/{product_id}", response_model=ProductServiceOut)
def public_product(
    product_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_any)],
):
    product = services.get_public_product(db, str(product_id))
    return serialize_service_product(product)


@router.post("/api/v1/inventory/reserve")
def inventory_reserve(
    payload: ReserveRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_b2c)],
):
    return services.reserve(db, payload)


@router.post("/api/v1/inventory/unreserve")
def inventory_unreserve(
    payload: UnreserveRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_b2c)],
):
    return services.unreserve(db, payload)


@router.get("/api/v1/inventory/orders/{order_id}/holds", response_model=OrderHoldsResponse)
def inventory_order_holds(
    order_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_b2c)],
):
    # Extension to the protocol: read-only view of what the warehouse holds for the order right now.
    return services.order_holds(db, str(order_id))


@router.post("/api/v1/moderation/events", status_code=204, response_class=Response)
@router.post("/api/v1/events/moderation", status_code=204, response_class=Response, include_in_schema=False)
def moderation_events(
    payload: ModerationEventRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[str, Depends(service_moderation)],
):
    # Canonical OpenAPI path is /api/v1/moderation/events; /events/moderation kept as alias for quest wording.
    services.apply_moderation_event(db, payload)
    return Response(status_code=204)
