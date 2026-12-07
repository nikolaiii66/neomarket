from __future__ import annotations

from uuid import UUID

from app.models import Product, SKU
from app.schemas import (
    BlockingReasonOut,
    CharacteristicOut,
    FieldReportOut,
    ImageOut,
    ProductOut,
    ProductPublicShortOut,
    ProductServiceOut,
    SKUPublicOut,
    SKUOut,
)


def serialize_sku(sku: SKU) -> SKUOut:
    images = [ImageOut(id=UUID(i.id), url=i.url, ordering=i.ordering) for i in sorted(sku.images, key=lambda x: x.ordering)]
    chars = [CharacteristicOut(id=UUID(c.id), name=c.name, value=c.value) for c in sku.characteristics]
    return SKUOut(
        id=UUID(sku.id),
        product_id=UUID(sku.product_id),
        name=sku.name,
        price=sku.price,
        discount=sku.discount,
        cost_price=sku.cost_price,
        stock_quantity=sku.stock_quantity,
        active_quantity=max(sku.stock_quantity - sku.reserved_quantity, 0),
        reserved_quantity=sku.reserved_quantity,
        article=sku.article,
        deleted=sku.deleted,
        images=images,
        characteristics=chars,
        created_at=sku.created_at,
        updated_at=sku.updated_at,
    )


def serialize_product(product: Product) -> ProductOut:
    blocked = product.status in {"BLOCKED", "HARD_BLOCKED"}
    reason_out = None
    if product.blocking_reason is not None or product.blocking_reason_id:
        # Canon (ProductDetailResponse): title = reference-catalog reason;
        # comment = this decision's moderator explanation (not the dictionary description).
        reason_id = product.blocking_reason_id or (product.blocking_reason.id if product.blocking_reason else None)
        title = product.blocking_reason.title if product.blocking_reason is not None else "Blocking reason"
        reason_out = BlockingReasonOut(
            id=UUID(reason_id),
            title=title,
            comment=product.moderator_comment or "",
        )
    return ProductOut(
        id=UUID(product.id),
        seller_id=UUID(product.seller_id),
        category_id=UUID(product.category_id),
        title=product.title,
        slug=product.slug,
        description=product.description,
        status=product.status,  # type: ignore[arg-type]
        deleted=product.deleted,
        blocked=blocked,
        blocking_reason_id=UUID(product.blocking_reason_id) if product.blocking_reason_id else None,
        blocking_reason=reason_out,
        moderator_comment=product.moderator_comment,
        images=[
            ImageOut(id=UUID(i.id), url=i.url, ordering=i.ordering)
            for i in sorted(product.images, key=lambda x: x.ordering)
        ],
        characteristics=[CharacteristicOut(id=UUID(c.id), name=c.name, value=c.value) for c in product.characteristics],
        skus=[serialize_sku(s) for s in product.skus if not s.deleted],  # type: ignore[misc]
        field_reports=[
            FieldReportOut(
                field_name=fr.field_name,
                comment=fr.message,
                message=fr.message,
                sku_id=UUID(fr.sku_id) if fr.sku_id else None,
                reason_id=UUID(fr.reason_id) if fr.reason_id else None,
            )
            for fr in product.field_reports
        ],
        created_at=product.created_at,
        updated_at=product.updated_at,
    )


def serialize_sku_service(sku: SKU) -> SKUPublicOut:
    return SKUPublicOut(
        id=UUID(sku.id),
        product_id=UUID(sku.product_id),
        name=sku.name,
        price=sku.price,
        discount=sku.discount,
        stock_quantity=sku.stock_quantity,
        active_quantity=max(sku.stock_quantity - sku.reserved_quantity, 0),
        article=sku.article,
        images=[
            ImageOut(id=UUID(i.id), url=i.url, ordering=i.ordering)
            for i in sorted(sku.images, key=lambda x: x.ordering)
        ],
        characteristics=[CharacteristicOut(id=UUID(c.id), name=c.name, value=c.value) for c in sku.characteristics],
    )


def serialize_service_product(product: Product) -> ProductServiceOut:
    """ProductPublicResponse of b2b/openapi.yaml: no cost_price / reserved_quantity, no visibility filtering."""
    return ProductServiceOut(
        id=UUID(product.id),
        seller_id=UUID(product.seller_id),
        category_id=UUID(product.category_id),
        title=product.title,
        slug=product.slug,
        description=product.description,
        status=product.status,  # type: ignore[arg-type]
        images=[
            ImageOut(id=UUID(i.id), url=i.url, ordering=i.ordering)
            for i in sorted(product.images, key=lambda x: x.ordering)
        ],
        characteristics=[CharacteristicOut(id=UUID(c.id), name=c.name, value=c.value) for c in product.characteristics],
        skus=[serialize_sku_service(s) for s in product.skus if not s.deleted],
        created_at=product.created_at,
        updated_at=product.updated_at,
    )


def _sku_current_price(sku: SKU) -> int:
    """Buyer-facing price: max(list price − absolute discount, 0) (canon b2b-flows.md:190–196)."""
    return max(int(sku.price) - max(int(sku.discount or 0), 0), 0)


def catalog_min_price(product: Product) -> int | None:
    """Min current price among in-stock SKUs — used for list min_price, filters, and price_* sorts."""
    prices = [
        _sku_current_price(s)
        for s in product.skus
        if not s.deleted and s.stock_quantity - s.reserved_quantity > 0
    ]
    return min(prices) if prices else None


def serialize_public_short(product: Product) -> ProductPublicShortOut:
    images = sorted(product.images, key=lambda x: x.ordering)
    return ProductPublicShortOut(
        id=UUID(product.id),
        title=product.title,
        slug=product.slug,
        status=product.status,  # type: ignore[arg-type]
        category_id=UUID(product.category_id),
        min_price=catalog_min_price(product) or 0,
        cover_image=images[0].url if images else None,
        created_at=product.created_at,
    )


def is_moderated_public_product(product: Product) -> bool:
    """Direct-link readable on the storefront: moderated and not deleted (stock may be zero)."""
    return (not product.deleted) and product.status == "MODERATED"


def is_visible_for_b2c(product: Product) -> bool:
    """List/catalog visibility: moderated, not deleted, and at least one SKU with active stock."""
    if not is_moderated_public_product(product):
        return False
    return any((not s.deleted) and (s.stock_quantity - s.reserved_quantity) > 0 for s in product.skus)
