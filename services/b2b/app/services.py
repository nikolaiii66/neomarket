from __future__ import annotations

import hashlib
import json
import re
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.models import (
    BlockingReason,
    Category,
    FieldReport,
    IdempotencyRecord,
    OutboxEvent,
    Product,
    ProductCharacteristic,
    ProductImage,
    Reservation,
    SKU,
    SKUCharacteristic,
    SKUImage,
)
from app.schemas import (
    InventoryItem,
    ModerationEventRequest,
    ProductCreate,
    ReserveRequest,
    SKUCreate,
    UnreserveRequest,
)
from app.outbox import enqueue_moderation_event, moderation_snapshot, safe_dispatch_pending_moderation_events
from app.serializers import catalog_min_price, is_visible_for_b2c, serialize_product

DEFAULT_REASON_TITLE = "Blocking reason"


def _slugify(title: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9]+", "-", title.strip().lower()).strip("-") or "product"
    return f"{base}-{uuid4().hex[:8]}"


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _load_product(db: Session, product_id: str) -> Product | None:
    return db.scalar(
        select(Product)
        .where(Product.id == product_id)
        .options(
            selectinload(Product.images),
            selectinload(Product.characteristics),
            selectinload(Product.field_reports),
            selectinload(Product.blocking_reason),
            selectinload(Product.skus).selectinload(SKU.images),
            selectinload(Product.skus).selectinload(SKU.characteristics),
        )
    )


def ensure_category(db: Session, category_id: str) -> Category:
    cat = db.get(Category, category_id)
    if not cat:
        raise _err(400, "INVALID_REQUEST", "Category not found")
    return cat


def create_product(db: Session, seller_id: str, payload: ProductCreate) -> Product:
    if payload.category_id is None:
        raise _err(400, "INVALID_REQUEST", "category_id is required")

    ensure_category(db, str(payload.category_id))
    product = Product(
        seller_id=seller_id,
        category_id=str(payload.category_id),
        title=payload.title,
        description=payload.description,
        slug=payload.slug or _slugify(payload.title),
        status="CREATED",
    )
    for img in payload.images:
        product.images.append(ProductImage(url=img.url, ordering=img.ordering))
    for ch in payload.characteristics:
        product.characteristics.append(ProductCharacteristic(name=ch.name, value=ch.value))
    db.add(product)
    db.commit()
    return _load_product(db, product.id)  # type: ignore[return-value]


def create_sku(db: Session, seller_id: str, payload: SKUCreate) -> tuple[SKU, Product]:
    product = _load_product(db, str(payload.product_id))
    if not product or product.deleted:
        raise _err(404, "not_found", "Product not found")
    if product.seller_id != seller_id:
        raise _err(403, "forbidden", "Not your product")
    if product.status == "HARD_BLOCKED":
        raise _err(403, "hard_blocked", "Product is hard-blocked")
    if payload.images is None or len(payload.images) < 1:
        raise _err(400, "INVALID_REQUEST", "At least one image is required")

    # US-B2B-02 state machine:
    #   CREATED (first SKU)    -> ON_MODERATION + PRODUCT_CREATED
    #   MODERATED / BLOCKED    -> ON_MODERATION + PRODUCT_EDITED (re-moderation)
    #   ON_MODERATION          -> no status change, no event
    was_first = not any(not s.deleted for s in product.skus)
    previous_status = product.status
    json_before = moderation_snapshot(product) if previous_status in {"MODERATED", "BLOCKED"} else None

    sku = SKU(
        name=payload.name,
        price=payload.price,
        discount=payload.discount,
        cost_price=payload.cost_price,
        article=payload.article,
        stock_quantity=payload.stock_quantity,
    )
    for img in payload.images:
        sku.images.append(SKUImage(url=img.url, ordering=img.ordering))
    for ch in payload.characteristics:
        sku.characteristics.append(SKUCharacteristic(name=ch.name, value=ch.value))
    sku.product = product
    db.add(sku)

    event_type: str | None = None
    if previous_status == "CREATED" and was_first:
        event_type = "PRODUCT_CREATED"
    elif previous_status in {"MODERATED", "BLOCKED"}:
        event_type = "PRODUCT_EDITED"

    if event_type:
        product.status = "ON_MODERATION"
        product.blocking_reason_id = None
        product.moderator_comment = None
        product.field_reports.clear()
        db.flush()
        enqueue_moderation_event(db, event_type, product, json_before=json_before)
    db.commit()
    if event_type:
        safe_dispatch_pending_moderation_events(db)
    product = _load_product(db, product.id)  # type: ignore[assignment]
    sku = next(s for s in product.skus if s.id == sku.id)
    return sku, product


def get_product_for_seller(db: Session, seller_id: str, product_id: str) -> Product:
    product = _load_product(db, product_id)
    if not product:
        raise _err(404, "not_found", "Product not found")
    if product.seller_id != seller_id:
        raise _err(404, "not_found", "Product not found")
    return product


def get_product_for_service(db: Session, service_name: str, product_id: str) -> Product:
    """Service-key read of GET /products/{id}.

    Moderation sees any existing product regardless of status/stock (needed for change snapshots);
    B2C is a storefront consumer and is bound by the B2C visibility rules.
    """
    product = _load_product(db, product_id)
    if not product or product.deleted:
        raise _err(404, "not_found", "Product not found")
    if service_name != "moderation" and not is_visible_for_b2c(product):
        raise _err(404, "not_found", "Product not found")
    return product


def update_product_for_seller(
    db: Session, seller_id: str, product_id: str, *, title: str | None = None, description: str | None = None
) -> Product:
    product = get_product_for_seller(db, seller_id, product_id)
    if product.status == "HARD_BLOCKED":
        raise _err(403, "hard_blocked", "Product is hard-blocked")
    if title is not None:
        product.title = title
    if description is not None:
        product.description = description
    db.commit()
    return _load_product(db, product.id)  # type: ignore[return-value]


def delete_product_for_seller(db: Session, seller_id: str, product_id: str) -> None:
    product = get_product_for_seller(db, seller_id, product_id)
    if product.status == "HARD_BLOCKED":
        raise _err(403, "hard_blocked", "Product is hard-blocked")
    product.deleted = True
    db.commit()


CATALOG_SORTS = ("price_asc", "price_desc", "created_desc", "popular")


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def _norm_value(value: str) -> str:
    return value.strip().lower()


def _characteristic_pairs(product: Product) -> set[tuple[str, str]]:
    pairs = {(_norm_key(c.name), _norm_value(c.value)) for c in product.characteristics}
    for sku in product.skus:
        if not sku.deleted:
            pairs |= {(_norm_key(c.name), _norm_value(c.value)) for c in sku.characteristics}
    return pairs


def _category_subtree(db: Session, category_id: str) -> set[str]:
    ids = {category_id}
    frontier = [category_id]
    while frontier:
        children = db.scalars(select(Category.id).where(Category.parent_id.in_(frontier))).all()
        frontier = [c for c in children if c not in ids]
        ids.update(frontier)
    return ids


def list_public_products(
    db: Session,
    *,
    limit: int = 20,
    offset: int = 0,
    ids: list[str] | None = None,
    category_id: str | None = None,
    search: str | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    seller_id: str | None = None,
    filters: dict[str, list[str]] | None = None,
    sort: str = "created_desc",
) -> tuple[list[Product], int]:
    """B2C catalog page: visible products only; filters and sort are applied before pagination.

    Returns (page_items, total_count) where total_count is the number of matches before pagination.
    """
    stmt = select(Product).where(Product.status == "MODERATED", Product.deleted.is_(False)).options(
        selectinload(Product.images),
        selectinload(Product.characteristics),
        selectinload(Product.skus).selectinload(SKU.images),
        selectinload(Product.skus).selectinload(SKU.characteristics),
    )
    if ids is not None:
        if not ids:
            return [], 0
        stmt = stmt.where(Product.id.in_(ids))
    if category_id:
        stmt = stmt.where(Product.category_id.in_(_category_subtree(db, category_id)))
    if seller_id:
        stmt = stmt.where(Product.seller_id == seller_id)

    matched = [p for p in db.scalars(stmt).all() if is_visible_for_b2c(p)]

    if search:
        needle = search.strip().lower()
        matched = [p for p in matched if needle in p.title.lower() or needle in p.description.lower()]
    if min_price is not None or max_price is not None:
        def in_range(product: Product) -> bool:
            price = catalog_min_price(product)
            return (
                price is not None
                and (min_price is None or price >= min_price)
                and (max_price is None or price <= max_price)
            )

        matched = [p for p in matched if in_range(p)]
    if filters:
        wanted = {_norm_key(k): {_norm_value(v) for v in vals} for k, vals in filters.items() if vals}

        def has_all(product: Product) -> bool:
            pairs = _characteristic_pairs(product)
            return all(any((key, value) in pairs for value in values) for key, values in wanted.items())

        matched = [p for p in matched if has_all(p)]

    by_newest = sorted(matched, key=lambda p: (p.created_at, p.id), reverse=True)
    if sort == "price_asc":
        ordered = sorted(by_newest, key=lambda p: catalog_min_price(p) or 0)
    elif sort == "price_desc":
        ordered = sorted(by_newest, key=lambda p: catalog_min_price(p) or 0, reverse=True)
    elif sort == "popular":
        ordered = sorted(by_newest, key=lambda p: sum(s.reserved_quantity for s in p.skus), reverse=True)
    else:
        ordered = by_newest
    return ordered[offset : offset + limit], len(ordered)


def get_public_product(db: Session, product_id: str) -> Product:
    product = _load_product(db, product_id)
    if not product or not is_visible_for_b2c(product):
        raise _err(404, "not_found", "Product not found")
    return product


def batch_public_products(db: Session, product_ids: list[str]) -> list[Product]:
    """Visible subset of the requested ids, in request order (duplicates collapsed, no 404 for hidden)."""
    unique_ids = list(dict.fromkeys(product_ids))
    if not unique_ids:
        return []
    stmt = (
        select(Product)
        .where(Product.id.in_(unique_ids))
        .options(
            selectinload(Product.images),
            selectinload(Product.characteristics),
            selectinload(Product.skus).selectinload(SKU.images),
            selectinload(Product.skus).selectinload(SKU.characteristics),
        )
    )
    by_id = {p.id: p for p in db.scalars(stmt).all() if is_visible_for_b2c(p)}
    return [by_id[i] for i in unique_ids if i in by_id]


def _hash_payload(data: dict) -> str:
    raw = json.dumps(data, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _idempotent(
    db: Session, scope: str, key: str, request_hash: str, compute
):
    existing = db.scalar(
        select(IdempotencyRecord).where(IdempotencyRecord.scope == scope, IdempotencyRecord.key == key)
    )
    if existing:
        if existing.request_hash != request_hash:
            raise _err(409, "idempotency_conflict", "Idempotency key reused with different payload")
        return json.loads(existing.response_json), existing.status_code

    body, status = compute()
    db.add(
        IdempotencyRecord(
            scope=scope,
            key=key,
            request_hash=request_hash,
            response_json=json.dumps(body, default=str),
            status_code=status,
        )
    )
    db.commit()
    return body, status


def reserve(db: Session, payload: ReserveRequest) -> dict:
    """All-or-nothing reserve with row locks (SELECT FOR UPDATE) + outbox OOS event."""
    req_hash = _hash_payload(payload.model_dump(mode="json"))

    def compute():
        # Phase 1: lock + validate every SKU before mutating (all-or-nothing).
        locked: list[tuple[SKU, int]] = []
        for item in payload.items:
            sku = db.scalar(
                select(SKU).where(SKU.id == str(item.sku_id)).with_for_update()
            )
            if not sku or sku.deleted:
                raise _err(404, "NOT_FOUND", f"SKU {item.sku_id} not found")
            available = sku.stock_quantity - sku.reserved_quantity  # active_quantity
            if available < item.quantity:
                raise _err(
                    409,
                    "INSUFFICIENT_STOCK",
                    "Not enough stock for one or more SKUs",
                )
            locked.append((sku, item.quantity))

        # Phase 2: apply reservations only after all checks pass.
        for sku, qty in locked:
            sku.reserved_quantity += qty
            existing = db.scalar(
                select(Reservation).where(
                    Reservation.order_id == str(payload.order_id),
                    Reservation.sku_id == sku.id,
                )
            )
            if existing:
                existing.quantity += qty
                existing.active = True
            else:
                db.add(
                    Reservation(
                        order_id=str(payload.order_id),
                        sku_id=sku.id,
                        quantity=qty,
                        active=True,
                    )
                )
            # active_quantity == stock - reserved; emit when it hits zero.
            if sku.stock_quantity - sku.reserved_quantity <= 0:
                db.add(
                    OutboxEvent(
                        topic="b2c",
                        payload_json=json.dumps(
                            {
                                "event_type": "SKU_OUT_OF_STOCK",
                                "sku_id": sku.id,
                                "product_id": sku.product_id,
                            }
                        ),
                    )
                )
        db.flush()
        body = {
            "order_id": str(payload.order_id),
            "items": [{"sku_id": str(i.sku_id), "quantity": i.quantity} for i in payload.items],
        }
        return body, 200

    body, status = _idempotent(db, "reserve", str(payload.idempotency_key), req_hash, compute)
    if status != 200:
        raise _err(status, "reserve_failed", "Reserve failed")
    return body


def unreserve(db: Session, payload: UnreserveRequest) -> dict:
    # Use order_id as idempotency scope key
    req_hash = _hash_payload(payload.model_dump(mode="json"))

    def compute():
        for item in payload.items:
            reservation = db.scalar(
                select(Reservation).where(
                    Reservation.order_id == str(payload.order_id),
                    Reservation.sku_id == str(item.sku_id),
                    Reservation.active.is_(True),
                )
            )
            sku = db.get(SKU, str(item.sku_id))
            if not reservation or not sku:
                raise _err(409, "unreserve_conflict", "Active reservation not found")
            if reservation.quantity < item.quantity:
                raise _err(409, "unreserve_conflict", "Cannot unreserve more than reserved")
            sku.reserved_quantity = max(sku.reserved_quantity - item.quantity, 0)
            reservation.quantity -= item.quantity
            if reservation.quantity == 0:
                reservation.active = False
        db.flush()
        return {
            "order_id": str(payload.order_id),
            "items": [{"sku_id": str(i.sku_id), "quantity": i.quantity} for i in payload.items],
        }, 200

    body, status = _idempotent(db, "unreserve", str(payload.order_id), req_hash, compute)
    return body


def _fetch_catalog_reason(reason_id: str) -> tuple[str, str] | None:
    if not settings.moderation_base_url:
        return None
    try:
        response = httpx.get(
            settings.moderation_base_url.rstrip("/") + "/api/v1/blocking-reasons",
            timeout=settings.moderation_timeout_seconds,
        )
        if response.status_code != 200:
            return None
        for item in response.json():
            if str(item.get("id")) == reason_id:
                return str(item.get("title") or ""), str(item.get("description") or "")
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    return None


def _ensure_blocking_reason(db: Session, reason_id: str) -> BlockingReason:
    reason = db.get(BlockingReason, reason_id)
    if reason is not None:
        return reason
    found = _fetch_catalog_reason(reason_id)
    title, comment = found if found and found[0] else (DEFAULT_REASON_TITLE, "")
    reason = BlockingReason(id=reason_id, title=title, comment=comment)
    db.add(reason)
    return reason


def apply_moderation_event(db: Session, payload: ModerationEventRequest) -> dict:
    req_hash = _hash_payload(payload.model_dump(mode="json"))

    def compute():
        product = _load_product(db, str(payload.product_id))
        if not product:
            raise _err(404, "not_found", "Product not found")
        if product.status == "HARD_BLOCKED" and payload.event_type != "BLOCKED":
            # ignore edits conceptually; still accept idempotent write
            return {"status": product.status}, 200

        if payload.event_type == "MODERATED":
            product.status = "MODERATED"
            product.blocking_reason_id = None
            product.moderator_comment = payload.moderator_comment
            product.field_reports.clear()
        elif payload.event_type == "BLOCKED":
            if not payload.blocking_reason_id:
                raise _err(400, "validation_error", "blocking_reason_id is required for BLOCKED")
            if payload.hard_block:
                product.status = "HARD_BLOCKED"
            else:
                product.status = "BLOCKED"
            reason_id = str(payload.blocking_reason_id)
            # The reason is a reference-catalog row owned by Moderation: it is resolved once and never
            # rewritten with decision-specific data (that lives in product.moderator_comment / field_reports).
            _ensure_blocking_reason(db, reason_id)
            product.blocking_reason_id = reason_id
            product.moderator_comment = payload.moderator_comment
            product.field_reports.clear()
            for fr in payload.field_reports or []:
                text = fr.message or fr.comment or ""
                product.field_reports.append(
                    FieldReport(
                        field_name=fr.field_name,
                        message=text,
                        reason_id=str(fr.reason_id) if fr.reason_id else None,
                        sku_id=str(fr.sku_id) if fr.sku_id else None,
                    )
                )
            # Canon: cascade PRODUCT_BLOCKED to B2C on soft and hard block.
            db.add(
                OutboxEvent(
                    topic="b2c",
                    payload_json=json.dumps(
                        {
                            "event_type": "PRODUCT_BLOCKED",
                            "product_id": product.id,
                            "hard_block": bool(payload.hard_block),
                        }
                    ),
                )
            )
        db.flush()
        return {"status": product.status, "product_id": product.id}, 200

    body, status = _idempotent(db, "moderation_event", str(payload.idempotency_key), req_hash, compute)
    return body


# re-export serializers used by routes
__all__ = [
    "create_product",
    "create_sku",
    "get_product_for_seller",
    "update_product_for_seller",
    "delete_product_for_seller",
    "list_public_products",
    "get_public_product",
    "reserve",
    "unreserve",
    "apply_moderation_event",
    "serialize_product",
    "ensure_category",
]
