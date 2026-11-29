from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid5

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.models import Product, SKU


@dataclass
class ReserveFailure:
    sku_id: str
    requested: int
    reason: str
    available: int | None = None


class B2BCatalogApi(Protocol):
    def batch_products(self, product_ids: list[str]) -> list[dict[str, Any]]:
        """Returns ProductPublicResponse cards (b2b/openapi.yaml) for the visible subset of product ids."""

    def list_products(self, params: list[tuple[str, str]]) -> dict[str, Any]:
        """GET /api/v1/public/products: {items, total_count, limit, offset} over visible products."""

    def get_product(self, product_id: str) -> dict[str, Any] | None:
        """GET /api/v1/public/products/{id}: the card, or None when B2B does not show the product (404)."""


class HttpB2BCatalogApi:
    """POST {B2B_BASE_URL}/api/v1/public/products/batch with the B2C service key."""

    def batch_products(self, product_ids: list[str]) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        for start in range(0, len(product_ids), MAX_BATCH):
            chunk = product_ids[start : start + MAX_BATCH]
            try:
                response = httpx.post(
                    settings.b2b_base_url.rstrip("/") + "/api/v1/public/products/batch",
                    json={"product_ids": chunk},
                    headers={"X-Service-Key": settings.b2b_service_key},
                    timeout=settings.b2b_timeout_seconds,
                )
            except httpx.HTTPError as exc:
                raise _b2b_unavailable() from exc
            if response.status_code != 200:
                raise _b2b_unavailable()
            cards.extend(response.json())
        return cards


    def list_products(self, params: list[tuple[str, str]]) -> dict[str, Any]:
        try:
            response = httpx.get(
                settings.b2b_base_url.rstrip("/") + "/api/v1/public/products",
                params=params,
                headers={"X-Service-Key": settings.b2b_service_key},
                timeout=settings.b2b_timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise _b2b_unavailable() from exc
        if response.status_code != 200:
            raise _b2b_unavailable()
        return response.json()


    def get_product(self, product_id: str) -> dict[str, Any] | None:
        try:
            response = httpx.get(
                settings.b2b_base_url.rstrip("/") + f"/api/v1/public/products/{product_id}",
                headers={"X-Service-Key": settings.b2b_service_key},
                timeout=settings.b2b_timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise _b2b_unavailable() from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise _b2b_unavailable()
        return response.json()


MAX_BATCH = 100
LIST_PAGE_SIZE = 100


def _b2b_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"code": "B2B_UNAVAILABLE", "message": "B2B service unavailable"},
    )


def _image_ref(images: list[dict[str, Any]]) -> dict[str, Any] | None:
    """ImageRef (b2c/openapi.yaml) for the first image by ordering; None when there is no image."""
    if not images:
        return None
    first = sorted(images, key=lambda i: i.get("ordering", 0))[0]
    return {
        "id": first.get("id") or str(uuid5(NAMESPACE_URL, first["url"])),
        "url": first["url"],
        "alt": first.get("alt") or "",
        "ordering": first.get("ordering", 0),
        "is_main": first.get("ordering", 0) == 0,
    }


@dataclass
class B2BClient:
    """Local/fake B2B client used by B2C for catalog enrichment and inventory.

    Tests can replace the app dependency with a subclass that forces reserve/unreserve
    failures or returns custom enrichment payloads.
    """

    unavailable: bool = False
    catalog_api: B2BCatalogApi | None = None
    force_reserve_failures: list[ReserveFailure] = field(default_factory=list)
    force_unreserve_fail: bool = False
    reservations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def raise_if_unavailable(self) -> None:
        if self.unavailable:
            # US-ORD-01 DoD: 503; US-CAT-01 also accepts 502/503.
            raise HTTPException(
                status_code=503,
                detail={"code": "B2B_UNAVAILABLE", "message": "B2B service unavailable"},
            )

    def catalog(self) -> B2BCatalogApi:
        return self.catalog_api or HttpB2BCatalogApi()

    def list_public_products(self, params: list[tuple[str, str]]) -> dict[str, Any]:
        self.raise_if_unavailable()
        return self.catalog().list_products(params)

    def get_public_product(self, product_id: str) -> dict[str, Any] | None:
        self.raise_if_unavailable()
        return self.catalog().get_product(product_id)

    def list_all_public_product_ids(self, params: list[tuple[str, str]]) -> list[str]:
        """Walks every page of the B2B public list for one filter set; the order is B2B's."""
        self.raise_if_unavailable()
        ids: list[str] = []
        offset = 0
        while True:
            page = self.catalog().list_products(
                [*params, ("limit", str(LIST_PAGE_SIZE)), ("offset", str(offset))]
            )
            ids.extend(item["id"] for item in page["items"])
            offset += LIST_PAGE_SIZE
            if not page["items"] or offset >= page["total_count"]:
                return ids

    def batch_public_products(self, product_ids: list[str]) -> dict[str, dict[str, Any]]:
        self.raise_if_unavailable()
        unique = list(dict.fromkeys(product_ids))
        if not unique:
            return {}
        return {card["id"]: card for card in self.catalog().batch_products(unique)}

    def enrich_skus(self, db: Session, sku_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Live view of SKUs for the cart: price, stock and status come from B2B at call time.

        The local B2C tables only provide identity (sku -> product_id) and a last-known hint that is used
        to label lines the B2B storefront no longer returns. B2B hides non-MODERATED, deleted and fully
        out-of-stock products, so such lines come back with ``live=False``.
        """
        self.raise_if_unavailable()
        unique_ids = list(dict.fromkeys(sku_ids))
        if not unique_ids:
            return {}
        rows = db.scalars(
            select(SKU)
            .where(SKU.id.in_(unique_ids))
            .options(
                selectinload(SKU.images),
                selectinload(SKU.product).selectinload(Product.images),
            )
        ).all()
        local = {sku.id: sku for sku in rows}
        product_ids = sorted({sku.product_id for sku in rows})
        cards = {c["id"]: c for c in self.catalog().batch_products(product_ids)} if product_ids else {}

        result: dict[str, dict[str, Any]] = {}
        for sku_id, sku in local.items():
            product = sku.product
            card = cards.get(sku.product_id)
            live_sku = None
            if card is not None:
                live_sku = next((s for s in card.get("skus", []) if s["id"] == sku_id), None)
            if card is not None and live_sku is not None:
                result[sku_id] = {
                    "sku_id": sku_id,
                    "live": True,
                    "sku_missing": False,
                    "sku_name": live_sku["name"],
                    "sku_code": live_sku.get("article") or sku.sku_code or sku_id,
                    "price": int(live_sku["price"]),
                    "active_quantity": int(live_sku["active_quantity"]),
                    "product_id": card["id"],
                    "product_title": card["title"],
                    "product_status": card["status"],
                    "product_deleted": False,
                    "image": _image_ref((live_sku.get("images") or []) or (card.get("images") or [])),
                }
                continue
            local_images = [
                {"id": i.id, "url": i.url, "ordering": i.ordering} for i in (sku.images or product.images)
            ]
            result[sku_id] = {
                "sku_id": sku_id,
                "live": False,
                "sku_missing": card is not None,
                "sku_name": sku.name,
                "sku_code": sku.sku_code or sku_id,
                "price": None,
                "active_quantity": 0,
                "product_id": product.id,
                "product_title": product.title,
                "product_status": card["status"] if card is not None else product.status,
                "product_deleted": bool(product.deleted or sku.deleted),
                "image": _image_ref(local_images),
            }
        return result

    def get_product(self, db: Session, product_id: str) -> Product | None:
        self.raise_if_unavailable()
        return db.scalar(
            select(Product)
            .where(Product.id == product_id)
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
                selectinload(Product.category),
                selectinload(Product.skus).selectinload(SKU.images),
                selectinload(Product.skus).selectinload(SKU.characteristics),
            )
        )

    def reserve(
        self,
        db: Session,
        *,
        order_id: str,
        idempotency_key: str,
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.raise_if_unavailable()
        if self.force_reserve_failures:
            return {
                "reserved": False,
                "failed_items": [
                    {
                        "sku_id": f.sku_id,
                        "requested": f.requested,
                        "reason": f.reason,
                        **({"available": f.available} if f.available is not None else {}),
                    }
                    for f in self.force_reserve_failures
                ],
            }

        failed: list[dict[str, Any]] = []
        loaded: list[tuple[SKU, int]] = []
        for item in items:
            sku_id = str(item["sku_id"])
            qty = int(item["quantity"])
            sku = db.get(SKU, sku_id)
            if not sku or sku.deleted:
                failed.append({"sku_id": sku_id, "requested": qty, "reason": "SKU_NOT_FOUND", "available": 0})
                continue
            product = db.get(Product, sku.product_id)
            if not product or product.deleted:
                failed.append({"sku_id": sku_id, "requested": qty, "reason": "PRODUCT_DELETED", "available": 0})
                continue
            if product.status in {"BLOCKED", "HARD_BLOCKED"}:
                failed.append({"sku_id": sku_id, "requested": qty, "reason": "PRODUCT_BLOCKED", "available": 0})
                continue
            if sku.active_quantity < qty:
                reason = "OUT_OF_STOCK" if sku.active_quantity <= 0 else "INSUFFICIENT_STOCK"
                failed.append(
                    {
                        "sku_id": sku_id,
                        "requested": qty,
                        "reason": reason,
                        "available": sku.active_quantity,
                    }
                )
                continue
            loaded.append((sku, qty))

        if failed:
            return {"reserved": False, "failed_items": failed}

        reserved_items = []
        for sku, qty in loaded:
            sku.active_quantity -= qty
            sku.reserved_quantity += qty
            reserved_items.append(
                {
                    "sku_id": sku.id,
                    "reserved_quantity": qty,
                    "remaining_stock": sku.active_quantity,
                }
            )
        db.flush()
        self.reservations[order_id] = [{"sku_id": s.id, "quantity": q} for s, q in loaded]
        return {"reserved": True, "items": reserved_items, "idempotency_key": idempotency_key}

    def unreserve(self, db: Session, *, order_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        self.raise_if_unavailable()
        if self.force_unreserve_fail:
            raise HTTPException(
                status_code=503,
                detail={"code": "B2B_UNAVAILABLE", "message": "Unreserve failed"},
            )
        for item in items:
            sku = db.get(SKU, str(item["sku_id"]))
            if not sku:
                continue
            qty = int(item["quantity"])
            sku.reserved_quantity = max(0, sku.reserved_quantity - qty)
            sku.active_quantity += qty
        db.flush()
        self.reservations.pop(order_id, None)
        return {"unreserved": True, "order_id": order_id}


_default_client = B2BClient()


def get_b2b_client() -> B2BClient:
    return _default_client


def set_b2b_client(client: B2BClient) -> None:
    global _default_client
    _default_client = client
