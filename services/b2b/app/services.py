from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import exists, select, update
from sqlalchemy.exc import IntegrityError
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
from app.outbox import (
    enqueue_moderation_event,
    enqueue_product_blocked,
    enqueue_sku_out_of_stock,
    has_pending_product_edited,
    moderation_snapshot,
    safe_dispatch_pending_b2c_events,
    safe_dispatch_pending_moderation_events,
)
from app.serializers import (
    catalog_min_price,
    is_moderated_public_product,
    is_visible_for_b2c,
    serialize_product,
)

DEFAULT_REASON_TITLE = "Blocking reason"
BLOCKED_STATUSES = ("BLOCKED", "HARD_BLOCKED")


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


def _next_version(product: Product) -> datetime:
    """New ``updated_at`` for a seller change: strictly after the current one.

    ``updated_at`` is the version Moderation echoes as ``expected_updated_at``; two edits within one
    clock tick (or a clock step back) must still produce different versions.
    """
    now = datetime.now(timezone.utc)
    current = product.updated_at
    if current is not None:
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if now <= current:
            now = current + timedelta(microseconds=1)
    return now


def create_sku(db: Session, seller_id: str, payload: SKUCreate) -> tuple[SKU, Product]:
    product = _load_product(db, str(payload.product_id))
    if not product or product.deleted:
        raise _err(404, "not_found", "Product not found")
    if product.seller_id != seller_id:
        raise _err(403, "forbidden", "Not your product")
    if product.status == "HARD_BLOCKED":
        raise _err(403, "hard_blocked", "Product is hard-blocked")

    # US-B2B-02 state machine:
    #   CREATED (first SKU)    -> ON_MODERATION + PRODUCT_CREATED
    #   MODERATED / BLOCKED    -> ON_MODERATION + PRODUCT_EDITED (re-moderation)
    #   ON_MODERATION          -> stays ON_MODERATION + PRODUCT_EDITED: the card under review changed,
    #       so the review restarts on the new version (flows/b2b-flows.md:262 — a new SKU must not
    #       reach the storefront without moderation; MOD-03 — an approve applies only to the
    #       version the moderator reviewed). Version (updated_at) is bumped for the MODERATED CAS.
    was_first = not any(not s.deleted for s in product.skus)
    previous_status = product.status
    json_before = (
        moderation_snapshot(product) if previous_status in {"MODERATED", "BLOCKED", "ON_MODERATION"} else None
    )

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
    elif previous_status in {"MODERATED", "BLOCKED", "ON_MODERATION"}:
        event_type = "PRODUCT_EDITED"

    if event_type:
        # CAS: a concurrent HARD_BLOCKED must not be cleared by seller SKU add.
        applied = db.execute(
            update(Product)
            .where(Product.id == product.id, Product.status != "HARD_BLOCKED")
            .values(
                status="ON_MODERATION",
                blocking_reason_id=None,
                moderator_comment=None,
                updated_at=_next_version(product),
            )
            .execution_options(synchronize_session=False)
        )
        if applied.rowcount != 1:
            db.rollback()
            raise _err(403, "hard_blocked", "Product is hard-blocked")
        product.field_reports.clear()
        db.flush()
        db.refresh(product)
        enqueue_moderation_event(db, event_type, product, json_before=json_before)
    else:
        # Still refuse if hard-blocked raced in while we attached a SKU without status change.
        still_ok = db.scalar(
            select(Product.id).where(Product.id == product.id, Product.status != "HARD_BLOCKED")
        )
        if still_ok is None:
            db.rollback()
            raise _err(403, "hard_blocked", "Product is hard-blocked")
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
    changed = (title is not None and title != product.title) or (
        description is not None and description != product.description
    )
    # A product that Moderation already knows (SKU added: ON_MODERATION/MODERATED/BLOCKED) is re-moderated when
    # the seller changes its content; CREATED products have no moderation ticket yet.
    in_moderation_flow = product.status in {"ON_MODERATION", "MODERATED", "BLOCKED"}
    json_before = moderation_snapshot(product) if changed and in_moderation_flow else None
    emit = changed and in_moderation_flow
    values: dict = {}
    if title is not None:
        values["title"] = title
    if description is not None:
        values["description"] = description
    if emit:
        values.update(
            status="ON_MODERATION",
            blocking_reason_id=None,
            moderator_comment=None,
            # Explicit version bump for MODERATED expected_updated_at CAS.
            updated_at=_next_version(product),
        )
    if values:
        # CAS: concurrent HARD_BLOCKED must win — do not clear status / rewrite card fields.
        applied = db.execute(
            update(Product)
            .where(Product.id == product.id, Product.status != "HARD_BLOCKED")
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if applied.rowcount != 1:
            db.rollback()
            raise _err(403, "hard_blocked", "Product is hard-blocked")
    if emit:
        product.field_reports.clear()
        db.flush()
        db.refresh(product)
        enqueue_moderation_event(db, "PRODUCT_EDITED", product, json_before=json_before)
    db.commit()
    if emit:
        safe_dispatch_pending_moderation_events(db)
    return _load_product(db, product.id)  # type: ignore[return-value]


def delete_product_for_seller(db: Session, seller_id: str, product_id: str) -> None:
    product = get_product_for_seller(db, seller_id, product_id)
    # Atomic soft-delete: concurrent HARD_BLOCKED must win (rowcount 0 → 403).
    cleared = db.execute(
        update(Product)
        .where(
            Product.id == product.id,
            Product.seller_id == seller_id,
            Product.status != "HARD_BLOCKED",
        )
        .values(deleted=True)
        .execution_options(synchronize_session=False)
    )
    if cleared.rowcount != 1:
        db.refresh(product)
        if product.status == "HARD_BLOCKED":
            raise _err(403, "hard_blocked", "Product is hard-blocked")
        raise _err(404, "not_found", "Product not found")
    db.commit()


CATALOG_SORTS = ("price_asc", "price_desc", "created_desc", "popular")


# OpenAPI filter keys are snake_case English (filters[brand]=…), while catalog
# characteristic names in the canon example are Cyrillic ("Бренд"). Map both to one key.
_CHARACTERISTIC_KEY_ALIASES = {
    "brand": "brand",
    "бренд": "brand",
    "memory": "memory",
    "память": "memory",
    # Canon full name "Объём памяти" / "Объем памяти" → same key as filters[memory]
    "объём_памяти": "memory",
    "объем_памяти": "memory",
    "color": "color",
    "цвет": "color",
    "original": "original",
    "оригинальный_товар": "original",
}


def _norm_key(value: str) -> str:
    # Keep Unicode letters (Cyrillic names) — [^a-z0-9] used to wipe them to "".
    key = re.sub(r"[^\w]+", "_", value.strip().casefold(), flags=re.UNICODE).strip("_")
    return _CHARACTERISTIC_KEY_ALIASES.get(key, key)


def _norm_value(value: str) -> str:
    return value.strip().casefold()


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
        # Split B2B/B2C DBs: unknown category → 404; existing empty category → empty page (200).
        if db.get(Category, category_id) is None:
            raise _err(404, "NOT_FOUND", f"Category with id {category_id} not found")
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
    """Direct deep link: moderated non-deleted cards open even when every SKU is out of stock.

    Catalog list / short cards still use ``is_visible_for_b2c`` (stock required).
    """
    product = _load_product(db, product_id)
    if not product or not is_moderated_public_product(product):
        raise _err(404, "not_found", "Product not found")
    return product


def _load_products_by_ids(db: Session, product_ids: list[str]) -> dict[str, Product]:
    unique_ids = list(dict.fromkeys(product_ids))
    if not unique_ids:
        return {}
    stmt = (
        select(Product)
        .where(Product.id.in_(unique_ids), Product.deleted.is_(False))
        .options(
            selectinload(Product.images),
            selectinload(Product.characteristics),
            selectinload(Product.skus).selectinload(SKU.images),
            selectinload(Product.skus).selectinload(SKU.characteristics),
        )
    )
    return {p.id: p for p in db.scalars(stmt).all()}


def batch_public_products(db: Session, product_ids: list[str]) -> list[Product]:
    """Catalog batch: same visibility as GET catalog (MODERATED + in-stock). Reference like-Ocean batch.

    ON_MODERATION / BLOCKED / OOS are omitted. Cart enrichment uses ``batch_cart_products`` instead.
    """
    unique_ids = list(dict.fromkeys(product_ids))
    by_id = _load_products_by_ids(db, unique_ids)
    return [by_id[i] for i in unique_ids if i in by_id and is_visible_for_b2c(by_id[i])]


def batch_cart_products(db: Session, product_ids: list[str]) -> list[Product]:
    """Cart enrichment batch: non-deleted products in request order (incl. blocked / OOS / on-moderation).

    Separate from catalog batch so B2C can label PRODUCT_BLOCKED / OUT_OF_STOCK accurately.
    """
    unique_ids = list(dict.fromkeys(product_ids))
    by_id = _load_products_by_ids(db, unique_ids)
    return [by_id[i] for i in unique_ids if i in by_id]


def get_public_sku(db: Session, sku_id: str) -> SKU:
    """Storefront SKU by id (OpenAPI getPublicSku). Only when the parent product is B2C-visible."""
    sku = db.scalar(
        select(SKU)
        .where(SKU.id == sku_id, SKU.deleted.is_(False))
        .options(
            selectinload(SKU.images),
            selectinload(SKU.characteristics),
            selectinload(SKU.product).selectinload(Product.images),
            selectinload(SKU.product).selectinload(Product.characteristics),
            selectinload(SKU.product).selectinload(Product.skus),
        )
    )
    if not sku or not is_visible_for_b2c(sku.product):
        raise _err(404, "not_found", "SKU not found")
    return sku


def _hash_payload(data: dict) -> str:
    raw = json.dumps(data, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _find_idempotency(db: Session, scope: str, key: str) -> IdempotencyRecord | None:
    return db.scalar(
        select(IdempotencyRecord).where(IdempotencyRecord.scope == scope, IdempotencyRecord.key == key)
    )


def _is_expired(record: IdempotencyRecord, ttl_seconds: int) -> bool:
    created = record.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created > timedelta(seconds=ttl_seconds)


def _replay(record: IdempotencyRecord, request_hash: str):
    if record.request_hash != request_hash:
        raise _err(409, "idempotency_conflict", "Idempotency key reused with different payload")
    return json.loads(record.response_json), record.status_code


def _idempotent(
    db: Session,
    scope: str,
    key: str,
    request_hash: str,
    compute,
    ttl_seconds: int | None = None,
    *,
    duplicate_raises: bool = False,
):
    existing = _find_idempotency(db, scope, key)
    if existing is not None and ttl_seconds is not None and _is_expired(existing, ttl_seconds):
        db.delete(existing)
        db.flush()
        existing = None
    if existing is not None:
        if duplicate_raises:
            raise _err(409, "DUPLICATE_EVENT", "idempotency_key already used")
        return _replay(existing, request_hash)

    try:
        body, status = compute()
    except HTTPException:
        db.rollback()
        raise
    db.add(
        IdempotencyRecord(
            scope=scope,
            key=key,
            request_hash=request_hash,
            response_json=json.dumps(body, default=str),
            status_code=status,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request with the same key committed first. Our whole transaction (including the
        # stock mutation) is rolled back, so the stored successful result is the single source of truth.
        db.rollback()
        if duplicate_raises:
            raise _err(409, "DUPLICATE_EVENT", "idempotency_key already used")
        winner = _find_idempotency(db, scope, key)
        if winner is None:
            raise
        return _replay(winner, request_hash)
    return body, status


# Serializes read-check-write sections on stock inside one process. SELECT ... FOR UPDATE is a no-op on SQLite,
# so the conditional UPDATEs below (stock guard in the WHERE clause) are what keeps counters correct across
# processes; FOR UPDATE additionally serializes writers on databases that support it.
_INVENTORY_LOCK = threading.RLock()


def _aggregate_items(items: list[InventoryItem]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for item in items:
        sku_id = str(item.sku_id)
        totals[sku_id] = totals.get(sku_id, 0) + item.quantity
    return totals


def _lock_skus(db: Session, sku_ids: list[str]) -> dict[str, SKU]:
    rows = db.scalars(
        select(SKU).where(SKU.id.in_(sku_ids)).order_by(SKU.id).with_for_update()
    ).all()
    return {sku.id: sku for sku in rows}


def _inventory_problem(sku_id: str, reason: str, requested: int, available: int) -> dict:
    return {"sku_id": sku_id, "reason": reason, "requested": requested, "available": available}


def _sku_gen_key(order_id: str, sku_id: str) -> str:
    # Fixed-width (sha256 hex = 64) key — fits idempotency_records.key on any engine.
    return _hash_payload({"order_id": order_id, "sku_id": sku_id})


def _order_sku_gen(db: Session, order_id: str, sku_id: str) -> int:
    """Reserve generation of one (order, SKU) hold; bumped only by a reserve of that SKU."""
    row = _find_idempotency(db, "order_sku_gen", _sku_gen_key(order_id, sku_id))
    if row is None:
        return 0
    try:
        return int(json.loads(row.response_json).get("gen", 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def _bump_order_sku_gen(db: Session, order_id: str, sku_id: str) -> int:
    """A new reserve of this SKU for this order starts a fresh unreserve journal for that SKU only.

    Reserving OTHER SKUs of the same order leaves this generation untouched, so a replay of an
    already-applied unreserve of this SKU still hits its saved result and never releases twice.
    """
    key = _sku_gen_key(order_id, sku_id)
    nxt = _order_sku_gen(db, order_id, sku_id) + 1
    existing = _find_idempotency(db, "order_sku_gen", key)
    if existing is not None:
        db.delete(existing)
        db.flush()
    db.add(
        IdempotencyRecord(
            scope="order_sku_gen",
            key=key,
            request_hash="gen",
            response_json=json.dumps({"gen": nxt}),
            status_code=200,
        )
    )
    db.flush()
    return nxt


def _stock_shortfall_reason(available: int) -> str:
    """Canon: zero balance is OUT_OF_STOCK; a positive but too-small balance is INSUFFICIENT_STOCK."""
    return "OUT_OF_STOCK" if available <= 0 else "INSUFFICIENT_STOCK"


def _reserve_conflict(problems: list[dict]) -> HTTPException:
    reasons = {p["reason"] for p in problems}
    code = reasons.pop() if len(reasons) == 1 else "RESERVE_CONFLICT"
    message = {
        "OUT_OF_STOCK": "One or more SKUs have zero available stock",
        "INSUFFICIENT_STOCK": "Not enough stock for one or more SKUs",
        "PRODUCT_BLOCKED": "One or more SKUs belong to a blocked product",
    }.get(code, "Some SKUs cannot be reserved")
    return HTTPException(
        status_code=409,
        detail={"code": code, "message": message, "details": {"skus": problems}},
    )


def reserve(db: Session, payload: ReserveRequest) -> dict:
    """All-or-nothing reserve: quantities are summed per SKU and checked against one available balance.

    Idempotent by ``idempotency_key`` (SQLite: BEGIN IMMEDIATE via db engine; other engines: unique key).
    Every decided outcome is stored under the key — success AND the stock/blocked 409 — so a copy of the
    request that reaches B2B late (after the caller timed out and released) can never create a hold.
    Notes for operators: unreserve ack is bound to per-(order, SKU) ``order_sku_gen`` (IdempotencyRecord);
    SKU_OUT_OF_STOCK outbox rows retry until B2C accepts — do not drop on transient 5xx.
    """
    req_hash = _hash_payload(payload.model_dump(mode="json"))
    requested = _aggregate_items(payload.items)
    order_id = str(payload.order_id)

    def compute():
        skus = _lock_skus(db, sorted(requested))
        missing = [sku_id for sku_id in requested if sku_id not in skus or skus[sku_id].deleted]
        if missing:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "NOT_FOUND",
                    "message": f"SKU {missing[0]} not found",
                    "details": {"sku_ids": missing},
                },
            )

        problems = []
        for sku_id, quantity in requested.items():
            sku = skus[sku_id]
            available = sku.stock_quantity - sku.reserved_quantity
            if sku.product.deleted or sku.product.status in BLOCKED_STATUSES:
                problems.append(_inventory_problem(sku_id, "PRODUCT_BLOCKED", quantity, available))
            elif available < quantity:
                problems.append(
                    _inventory_problem(sku_id, _stock_shortfall_reason(available), quantity, available)
                )
        if problems:
            # Decided before any stock mutation → stored under the key like a success: a duplicate or
            # late-arriving copy of this request gets the same 409 and can never reserve afterwards.
            return _reserve_conflict(problems).detail, 409

        for sku_id, quantity in requested.items():
            guarded = db.execute(
                update(SKU)
                .where(SKU.id == sku_id, SKU.stock_quantity - SKU.reserved_quantity >= quantity)
                .values(reserved_quantity=SKU.reserved_quantity + quantity)
                .execution_options(synchronize_session=False)
            )
            if guarded.rowcount != 1:
                sku = skus[sku_id]
                db.refresh(sku)
                available = sku.stock_quantity - sku.reserved_quantity
                raise _reserve_conflict(
                    [
                        _inventory_problem(
                            sku_id, _stock_shortfall_reason(available), quantity, available
                        )
                    ]
                )
            reservation = db.scalar(
                select(Reservation).where(Reservation.order_id == order_id, Reservation.sku_id == sku_id)
            )
            if reservation:
                reservation.quantity += quantity
                reservation.active = True
            else:
                db.add(Reservation(order_id=order_id, sku_id=sku_id, quantity=quantity, active=True))

        for sku_id in requested:
            sku = skus[sku_id]
            db.refresh(sku)
            if sku.stock_quantity - sku.reserved_quantity <= 0:
                enqueue_sku_out_of_stock(db, sku)
        # New hold generation per reserved SKU: a later unreserve of THIS SKU is a new operation,
        # while journaled unreserves of the order's other SKUs keep their saved results.
        for sku_id in requested:
            _bump_order_sku_gen(db, order_id, sku_id)
        # Track reserve idempotency keys per order so unreserve can tombstone them.
        meta = _find_idempotency(db, "reserve_order", order_id)
        keys: list[str] = []
        if meta is not None:
            try:
                keys = list(json.loads(meta.response_json).get("keys") or [])
            except (TypeError, ValueError, AttributeError):
                keys = []
            db.delete(meta)
            db.flush()
        key = str(payload.idempotency_key)
        if key not in keys:
            keys.append(key)
        db.add(
            IdempotencyRecord(
                scope="reserve_order",
                key=order_id,
                request_hash="keys",
                response_json=json.dumps({"keys": keys}),
                status_code=200,
            )
        )
        db.flush()
        return {
            "order_id": order_id,
            "status": "RESERVED",
            "reserved_at": datetime.now(timezone.utc).isoformat(),
        }, 200

    with _INVENTORY_LOCK:
        existing = _find_idempotency(db, "reserve", str(payload.idempotency_key))
        if existing is not None and existing.status_code == 409:
            try:
                tomb = json.loads(existing.response_json)
            except (TypeError, ValueError):
                tomb = {}
            if tomb.get("code") == "RESERVE_RELEASED":
                raise _err(
                    409,
                    "RESERVE_RELEASED",
                    tomb.get("message")
                    or "Reservation was released; retry with a new idempotency key",
                )
        body, status = _idempotent(
            db,
            "reserve",
            str(payload.idempotency_key),
            req_hash,
            compute,
            ttl_seconds=settings.reserve_idempotency_ttl_seconds,
        )
        if status == 409 and isinstance(body, dict) and body.get("code") == "RESERVE_RELEASED":
            raise _err(409, "RESERVE_RELEASED", body.get("message") or "Reservation was released")
        if status == 409:
            raise HTTPException(status_code=409, detail=body)
    safe_dispatch_pending_b2c_events(db)
    return body


def unreserve(db: Session, payload: UnreserveRequest) -> dict:
    """Releases reserved quantities; idempotent per order_id. Quantities are summed per SKU.

    Journal (keyless request, the protocol shape): every applied request is recorded PER LINE —
    one record per (order_id, SKU, reserve generation of that SKU, normalized request). Normalized =
    quantities summed per SKU and sorted, so reordering / splitting lines is the same request. On a
    repeat each line is decided on its own:
    * the line's SKU has not been reserved again since the request was applied → that line is a
      replay and is NOT released again (after other partial unreserves of the order and after new
      reserves of OTHER SKUs of the order alike);
    * the line's SKU got a new reserve (its generation moved) → the hold is new, so that line is
      released again.
    A repeat of a two-SKU request after a new reserve of only the first SKU therefore releases only
    the first SKU's new hold; the second SKU's hold does not change. A full replay (no line moved)
    returns the saved 200.

    Optional ``idempotency_key`` (extension; the protocol body is unchanged and the key may be
    omitted): the request is journaled under (order_id, key) instead, so two DIFFERENT operations with
    identical bodies — e.g. releasing the remaining 2 units after an earlier release of 2 units — are
    not mistaken for a replay of each other. The same key replays the saved 200; the same key with a
    different body → 409 idempotency_conflict. Either way B2B never releases more than the order holds.
    """
    requested = _aggregate_items(payload.items)
    order_id = str(payload.order_id)
    req_hash = _hash_payload({"order_id": order_id, "items": sorted(requested.items())})

    def compute(lines: dict[str, int]):
        skus = _lock_skus(db, sorted(lines))
        problems = []
        reservations: dict[str, Reservation] = {}
        held_by_sku: dict[str, int] = {}
        for sku_id, quantity in lines.items():
            reservation = db.scalar(
                select(Reservation).where(
                    Reservation.order_id == order_id,
                    Reservation.sku_id == sku_id,
                    Reservation.active.is_(True),
                )
            )
            held = reservation.quantity if reservation else 0
            held_by_sku[sku_id] = held
            if held == 0:
                problems.append(_inventory_problem(sku_id, "RESERVATION_NOT_FOUND", quantity, held))
            elif held < quantity:
                problems.append(_inventory_problem(sku_id, "RESERVATION_MISMATCH", quantity, held))
            else:
                reservations[sku_id] = reservation
        # Already fully released for every line → idempotent 200 (nothing to free).
        if held_by_sku and all(h == 0 for h in held_by_sku.values()):
            body = {
                "order_id": order_id,
                "status": "UNRESERVED",
                "processed_at": datetime.now(timezone.utc).isoformat(),
            }
            return body, 200
        if problems:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "unreserve_conflict",
                    "message": "Active reservation not found or smaller than requested",
                    "details": {"skus": problems},
                },
            )

        for sku_id, quantity in lines.items():
            guarded = db.execute(
                update(SKU)
                .where(SKU.id == sku_id, SKU.reserved_quantity >= quantity)
                .values(reserved_quantity=SKU.reserved_quantity - quantity)
                .execution_options(synchronize_session=False)
            )
            if guarded.rowcount != 1:
                raise _err(409, "unreserve_conflict", f"Reserved stock of SKU {sku_id} is lower than requested")
            reservation = reservations[sku_id]
            reservation.quantity -= quantity
            if reservation.quantity == 0:
                reservation.active = False
        # Tombstone reserve idempotency keys for this order → replay yields RESERVE_RELEASED.
        meta = _find_idempotency(db, "reserve_order", order_id)
        if meta is not None:
            try:
                keys = list(json.loads(meta.response_json).get("keys") or [])
            except (TypeError, ValueError, AttributeError):
                keys = []
            for key in keys:
                rec = _find_idempotency(db, "reserve", key)
                if rec is not None:
                    rec.response_json = json.dumps(
                        {
                            "code": "RESERVE_RELEASED",
                            "message": "Reservation was released; retry with a new idempotency key",
                        }
                    )
                    rec.status_code = 409
            db.delete(meta)
        db.flush()
        return {
            "order_id": order_id,
            "status": "UNRESERVED",
            "processed_at": datetime.now(timezone.utc).isoformat(),
        }, 200

    with _INVENTORY_LOCK:
        if payload.idempotency_key is not None:
            key_journal = _hash_payload({"order_id": order_id, "idempotency_key": str(payload.idempotency_key)})
            body, _ = _idempotent(db, "unreserve_key", key_journal, req_hash, lambda: compute(requested))
            return body
        for _ in range(3):
            gens = {sku_id: _order_sku_gen(db, order_id, sku_id) for sku_id in sorted(requested)}
            # Fixed-width keys (sha256) — fit idempotency_records.key on any engine.
            line_keys = {
                sku_id: _hash_payload(
                    {"order_id": order_id, "sku_id": sku_id, "gen": gen, "request": req_hash}
                )
                for sku_id, gen in gens.items()
            }
            applied = {sku_id: _find_idempotency(db, "unreserve_line", key) for sku_id, key in line_keys.items()}
            fresh = {sku_id: requested[sku_id] for sku_id in sorted(requested) if applied[sku_id] is None}
            if not fresh:
                # Every line of this request was already applied to the hold it still refers to.
                return json.loads(applied[min(applied)].response_json)
            try:
                body, status = compute(fresh)
            except HTTPException:
                db.rollback()
                raise
            response_json = json.dumps(body, default=str)
            for sku_id in fresh:
                db.add(
                    IdempotencyRecord(
                        scope="unreserve_line",
                        key=line_keys[sku_id],
                        request_hash=req_hash,
                        response_json=response_json,
                        status_code=status,
                    )
                )
            try:
                db.commit()
            except IntegrityError:
                # A concurrent copy of this request recorded (some of) the lines first; our stock change is
                # rolled back with it. Re-evaluate: lines it applied replay, the rest are applied now.
                db.rollback()
                continue
            return body
        raise _err(409, "unreserve_conflict", "Concurrent unreserve of the same lines; retry")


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


_MODERATION_LOCK = threading.RLock()


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _validate_moderation_decision(payload: ModerationEventRequest) -> None:
    """Request-body rules run even when the product is already HARD_BLOCKED (immutability ≠ skip validation)."""
    if payload.event_type == "BLOCKED" and not payload.blocking_reason_id:
        raise _err(400, "validation_error", "blocking_reason_id is required for BLOCKED")


# Test hook: runs after product read, before the MODERATED CAS UPDATE (unit Barrier TOCTOU).
moderated_cas_probe = None


def apply_moderation_event(db: Session, payload: ModerationEventRequest) -> dict:
    req_hash = _hash_payload(payload.model_dump(mode="json"))
    # Body rules run before any status short-circuit (HARD_BLOCKED immutability must not skip validation).
    _validate_moderation_decision(payload)

    def compute():
        product = db.scalar(
            select(Product)
            .where(Product.id == str(payload.product_id))
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
                selectinload(Product.field_reports),
                selectinload(Product.blocking_reason),
                selectinload(Product.skus).selectinload(SKU.images),
                selectinload(Product.skus).selectinload(SKU.characteristics),
            )
            .with_for_update()
        )
        if not product:
            raise _err(404, "not_found", "Product not found")

        if product.status == "HARD_BLOCKED":
            # Terminal after a valid body: neither approve nor soft block may change it or emit events.
            return {"status": product.status, "product_id": product.id}, 200

        if payload.event_type == "MODERATED":
            if moderated_cas_probe is not None:
                moderated_cas_probe(db, product)

            expected = _utc_naive(payload.expected_updated_at)
            # Pending PRODUCT_EDITED folded into the same UPDATE WHERE (no separate TOCTOU SELECT).
            pending_edited = exists(
                select(OutboxEvent.id).where(
                    OutboxEvent.topic == "moderation",
                    OutboxEvent.delivered_at.is_(None),
                    OutboxEvent.payload_json.contains('"event_type": "PRODUCT_EDITED"'),
                    OutboxEvent.payload_json.contains(f'"product_id": "{product.id}"'),
                )
            )
            where = [
                Product.id == product.id,
                Product.status != "HARD_BLOCKED",
                ~pending_edited,
            ]
            if expected is not None:
                # Atomic freshness: same UPDATE refuses if seller bumped updated_at (B2B clock).
                where.append(Product.updated_at == expected)
            elif product.status == "ON_MODERATION":
                # Legacy fallback when Moderation omits expected_updated_at (direct API / old clients).
                occurred = _utc_naive(payload.occurred_at)
                product_updated = _utc_naive(product.updated_at)
                if occurred is not None and product_updated is not None and product_updated > occurred:
                    raise _err(
                        409,
                        "product_edited_pending",
                        "Product changed after the moderation decision; approve would publish an unreviewed card",
                    )

            cleared = db.execute(
                update(Product)
                .where(*where)
                .values(
                    status="MODERATED",
                    blocking_reason_id=None,
                    moderator_comment=payload.moderator_comment,
                )
                .execution_options(synchronize_session=False)
            )
            if cleared.rowcount != 1:
                db.refresh(product)
                if product.status == "HARD_BLOCKED":
                    return {"status": product.status, "product_id": product.id}, 200
                if (
                    expected is not None
                    or has_pending_product_edited(db, product.id)
                    or (
                        product.status == "ON_MODERATION"
                        and expected is None
                        and _utc_naive(product.updated_at)
                        and _utc_naive(payload.occurred_at)
                        and _utc_naive(product.updated_at) > _utc_naive(payload.occurred_at)
                    )
                ):
                    raise _err(
                        409,
                        "product_edited_pending",
                        "Product changed after the moderation decision; approve would publish an unreviewed card",
                    )
                return {"status": product.status, "product_id": product.id}, 200
            product.field_reports.clear()
            db.refresh(product)
        elif payload.event_type == "BLOCKED":
            reason_id = str(payload.blocking_reason_id)
            # The reason is a reference-catalog row owned by Moderation: it is resolved once and never
            # rewritten with decision-specific data (that lives in product.moderator_comment / field_reports).
            _ensure_blocking_reason(db, reason_id)
            new_status = "HARD_BLOCKED" if payload.hard_block else "BLOCKED"
            if payload.hard_block:
                # Hard always wins over soft/approve racing in this process.
                applied = db.execute(
                    update(Product)
                    .where(Product.id == product.id)
                    .values(
                        status="HARD_BLOCKED",
                        blocking_reason_id=reason_id,
                        moderator_comment=payload.moderator_comment,
                    )
                    .execution_options(synchronize_session=False)
                )
            else:
                applied = db.execute(
                    update(Product)
                    .where(Product.id == product.id, Product.status != "HARD_BLOCKED")
                    .values(
                        status="BLOCKED",
                        blocking_reason_id=reason_id,
                        moderator_comment=payload.moderator_comment,
                    )
                    .execution_options(synchronize_session=False)
                )
            if applied.rowcount != 1:
                db.refresh(product)
                return {"status": product.status, "product_id": product.id}, 200
            db.refresh(product)
            product.field_reports.clear()
            for fr in payload.field_reports or []:
                product.field_reports.append(
                    FieldReport(
                        field_name=fr.field_name,
                        message=fr.comment,
                        reason_id=str(fr.reason_id) if fr.reason_id else None,
                        sku_id=str(fr.sku_id) if fr.sku_id else None,
                    )
                )
            # Canon: cascade PRODUCT_BLOCKED to B2C on soft and hard block (idempotent per moderation event).
            enqueue_product_blocked(db, product, payload.moderator_comment)
            product.status = new_status
        db.flush()
        return {"status": product.status, "product_id": product.id}, 200

    # Hold the lock through commit so an in-flight approve/soft cannot overwrite a hard block on SQLite.
    with _MODERATION_LOCK:
        # protocols b2b/openapi.yaml (~1035): 204 = accepted or duplicate. Canon events-schema.md:190–192
        # replay → 200/ack. Arbiter 409 DUPLICATE_EVENT applies to B2C ingest, not B2B moderation events.
        body, status = _idempotent(
            db,
            "moderation_event",
            str(payload.idempotency_key),
            req_hash,
            compute,
            ttl_seconds=settings.moderation_event_idempotency_ttl_seconds,
            duplicate_raises=False,
        )
    safe_dispatch_pending_b2c_events(db)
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
    "batch_public_products",
    "batch_cart_products",
    "get_public_sku",
    "reserve",
    "unreserve",
    "apply_moderation_event",
    "serialize_product",
    "ensure_category",
]
