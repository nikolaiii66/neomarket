from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urljoin
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.models import Category, Product, ProductImage, SKU, SKUImage

logger = logging.getLogger(__name__)

# RFC 3986 absolute http(s) URI, ASCII only (``re.ASCII`` + explicit [0-9]: Python ``\d`` would
# also match non-ASCII digits such as "٨٠"). Host = reg-name / IPv4 / IP-literal; port = *DIGIT.
# userinfo is not accepted: a public storefront image must not carry credentials.
_UNRESERVED_SUB = r"A-Za-z0-9\-._~!$&'()*+,;="
_PCT = r"%[0-9A-Fa-f]{2}"
_PCHAR = rf"(?:[{_UNRESERVED_SUB}:@]|{_PCT})"
_ABS_HTTP_URL_RE = re.compile(
    rf"^(?P<scheme>[Hh][Tt][Tt][Pp][Ss]?)://"
    rf"(?P<host>\[[0-9A-Fa-f:.]+\]|(?:[{_UNRESERVED_SUB}]|{_PCT})+)"
    rf"(?::(?P<port>[0-9]*))?"
    rf"(?P<path>(?:/{_PCHAR}*)*)"
    rf"(?:\?(?:{_PCHAR}|[/?])*)?"
    rf"(?:#(?:{_PCHAR}|[/?])*)?$",
    re.ASCII,
)


def _is_rfc3986_http_url(url: str) -> bool:
    if not url.isascii():
        return False
    m = _ABS_HTTP_URL_RE.match(url)
    if not m:
        return False
    host = m["host"]
    if host.startswith("["):
        import ipaddress

        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
    return True


def _public_image_url(raw: Any) -> str | None:
    """Normalize a B2B image URL for the storefront; anything that is not an RFC 3986 http(s) URI → None."""
    if raw is None:
        return None
    url = str(raw).strip()
    if not url:
        return None
    if url.startswith("/") and not url.startswith("//"):
        base = (settings.b2b_public_media_base_url or "").strip().rstrip("/")
        if not base:
            return None
        url = urljoin(base + "/", url.lstrip("/"))
    if not _is_rfc3986_http_url(url):
        return None
    return url


class B2BCatalogApi(Protocol):
    def batch_products(self, product_ids: list[str]) -> list[dict[str, Any]]:
        """Catalog batch: publishable cards only (MODERATED + in-stock), same visibility as GET catalog."""

    def cart_batch_products(self, product_ids: list[str]) -> list[dict[str, Any]]:
        """Cart enrichment batch: non-deleted cards (blocked / on-moderation / zero-stock included)."""

    def list_products(self, params: list[tuple[str, str]]) -> dict[str, Any]:
        """GET /api/v1/public/products: {items, total_count, limit, offset} over visible products.

        Raises 404 NOT_FOUND when ``category_id`` is unknown in B2B.
        """

    def category_exists(self, category_id: str) -> bool:
        """True when the category id exists in the B2B catalog DB (split from B2C)."""

    def get_product(self, product_id: str) -> dict[str, Any] | None:
        """GET /api/v1/public/products/{id}: the card, or None when B2B does not show the product (404)."""

    def get_sku(self, sku_id: str) -> dict[str, Any] | None:
        """GET /api/v1/public/skus/{id}: storefront SKU, or None when not found / not visible."""

    def reserve(self, *, order_id: str, idempotency_key: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """POST /api/v1/inventory/reserve (all-or-nothing).

        Returns ``{"reserved": True}`` or ``{"reserved": False, "failed_items": [...]}`` when B2B answers 409.
        Transport errors and unexpected statuses raise 503 B2B_UNAVAILABLE.
        """

    def unreserve(self, *, order_id: str, items: list[dict[str, Any]]) -> None:
        """POST /api/v1/inventory/unreserve; raises 503 B2B_UNAVAILABLE on any failure."""


class HttpB2BCatalogApi:
    """HTTP adapter for B2B public catalog + cart enrichment endpoints."""

    def _post_product_ids(self, path: str, product_ids: list[str]) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        for start in range(0, len(product_ids), MAX_BATCH):
            chunk = product_ids[start : start + MAX_BATCH]
            try:
                response = httpx.post(
                    settings.b2b_base_url.rstrip("/") + path,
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

    def batch_products(self, product_ids: list[str]) -> list[dict[str, Any]]:
        return self._post_product_ids("/api/v1/public/products/batch", product_ids)

    def cart_batch_products(self, product_ids: list[str]) -> list[dict[str, Any]]:
        return self._post_product_ids("/api/v1/public/products/cart-batch", product_ids)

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
        if response.status_code == 404:
            try:
                detail = response.json()
            except ValueError:
                detail = {"code": "NOT_FOUND", "message": "Category not found"}
            raise HTTPException(status_code=404, detail=detail)
        if response.status_code != 200:
            raise _b2b_unavailable()
        return response.json()

    def category_exists(self, category_id: str) -> bool:
        try:
            response = httpx.get(
                settings.b2b_base_url.rstrip("/") + "/api/v1/public/products",
                params=[("category_id", category_id), ("limit", "1"), ("offset", "0")],
                headers={"X-Service-Key": settings.b2b_service_key},
                timeout=settings.b2b_timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise _b2b_unavailable() from exc
        if response.status_code == 404:
            return False
        if response.status_code != 200:
            raise _b2b_unavailable()
        return True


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

    def get_sku(self, sku_id: str) -> dict[str, Any] | None:
        try:
            response = httpx.get(
                settings.b2b_base_url.rstrip("/") + f"/api/v1/public/skus/{sku_id}",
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


    def _post_inventory(self, path: str, body: dict[str, Any]) -> httpx.Response:
        try:
            return httpx.post(
                settings.b2b_base_url.rstrip("/") + path,
                json=body,
                headers={"X-Service-Key": settings.b2b_service_key},
                timeout=settings.b2b_timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise _b2b_unavailable() from exc

    def reserve(self, *, order_id: str, idempotency_key: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        response = self._post_inventory(
            "/api/v1/inventory/reserve",
            {"idempotency_key": idempotency_key, "order_id": order_id, "items": items},
        )
        if response.status_code == 200:
            return {"reserved": True}
        if response.status_code == 409:
            try:
                body = response.json()
            except ValueError:
                body = {}
            if isinstance(body, dict) and body.get("code") == "RESERVE_RELEASED":
                return {"reserved": False, "released": True, "code": "RESERVE_RELEASED"}
            return {"reserved": False, "failed_items": _failed_items(response, items)}
        if response.status_code == 404:
            return {"reserved": False, "failed_items": _failed_items(response, items)}
        raise _b2b_unavailable()
    def unreserve(self, *, order_id: str, items: list[dict[str, Any]]) -> None:
        """Release the order's hold in B2B; returns only when NO line of the order is still held.

        B2B unreserve is all-or-nothing and its 409 lists only the problem lines (``details.skus`` with
        the quantity still ``available`` in the order's hold). The request is narrowed to what B2B
        actually still holds and re-sent until B2B answers 200:
        * ``RESERVATION_NOT_FOUND`` — nothing of that line is held any more → drop the line;
        * ``RESERVATION_MISMATCH`` with ``0 < available < requested`` — part of the line was already
          released (e.g. by an earlier partial unreserve) → release exactly the remaining ``available``.
        Every requested line NOT_FOUND = hold already gone (idempotent success). Anything else (unknown
        reason, unusable body, transport error) means stock may still be held → 503, caller retries.

        A narrowed request is a NEW release, not a repeat of anything sent before: it carries its own
        fresh ``idempotency_key``. Without it B2B (journal keyed by the request body) would answer a
        narrowed body that happens to equal an earlier release — e.g. "release the remaining 1 of B"
        after an earlier "release 1 of B" — with that earlier saved 200 and release nothing, and the
        order would be marked CANCELLED while stock is still held. B2B never releases more than the
        order holds, so a fresh key per narrowed send cannot over-release on a lost-response retry.

        Success is only ever concluded from B2B's answer to the FULL original request: a 200 to a
        narrowed send is followed by the original request again, which B2B answers with 200 only when
        nothing of the order is held any more (otherwise its 409 shows what is still held and narrowing
        continues). So even a confirmation that released nothing cannot complete the caller's cancel.
        """
        pending: dict[str, int] = {}
        for item in items:
            sku_id = str(item["sku_id"])
            pending[sku_id] = pending.get(sku_id, 0) + int(item["quantity"])
        original = dict(pending)
        narrowed_send = False
        for _ in range(5):
            body: dict[str, Any] = {
                "order_id": order_id,
                "items": [{"sku_id": k, "quantity": v} for k, v in pending.items()],
            }
            if narrowed_send:
                body["idempotency_key"] = str(uuid4())
            response = self._post_inventory("/api/v1/inventory/unreserve", body)
            if response.status_code == 200:
                if not narrowed_send:
                    return
                # The narrowed remainder was accepted — confirm with the original request that the order's
                # hold is really gone before reporting success.
                pending, narrowed_send = dict(original), False
                continue
            if response.status_code != 409:
                raise _b2b_unavailable()
            problems = _unreserve_problems(response)
            if problems is None:
                raise _b2b_unavailable()
            narrowed = dict(pending)
            for sku_id, (reason, available) in problems.items():
                if sku_id not in narrowed:
                    raise _b2b_unavailable()
                if reason == "RESERVATION_NOT_FOUND":
                    narrowed.pop(sku_id)
                elif reason == "RESERVATION_MISMATCH" and available is not None and 0 < available < narrowed[sku_id]:
                    narrowed[sku_id] = available
                else:
                    raise _b2b_unavailable()
            if not narrowed:
                return
            pending = narrowed
            narrowed_send = True
        raise _b2b_unavailable()


def _unreserve_problems(response: httpx.Response) -> dict[str, tuple[str, int | None]] | None:
    """``{sku_id: (reason, available)}`` from a B2B unreserve 409 (``details.skus``); None if unusable.

    ``available`` is the quantity B2B still holds for that line of the order (None if absent/invalid).
    """
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    details = body.get("details")
    if not isinstance(details, dict):
        return None
    skus = details.get("skus")
    if not isinstance(skus, list) or not skus:
        return None
    out: dict[str, tuple[str, int | None]] = {}
    for p in skus:
        if not isinstance(p, dict) or not p.get("sku_id"):
            return None
        raw = p.get("available")
        available = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None
        out[str(p["sku_id"])] = (str(p.get("reason") or ""), available)
    return out


def _failed_items(response: httpx.Response, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Problem SKUs from a B2B 409 (`details.skus`) or 404 (`details.sku_ids`) body."""
    try:
        detail = response.json()
    except ValueError:
        raise _b2b_unavailable() from None
    details = detail.get("details") if isinstance(detail, dict) else None
    if not isinstance(details, dict):
        raise _b2b_unavailable()
    if isinstance(details.get("skus"), list):
        return [
            {
                "sku_id": str(p["sku_id"]),
                "reason": p.get("reason", "RESERVE_FAILED"),
                "requested": p.get("requested"),
                "available": p.get("available"),
            }
            for p in details["skus"]
        ]
    if isinstance(details.get("sku_ids"), list):
        requested = {str(i["sku_id"]): i["quantity"] for i in items}
        return [
            {"sku_id": str(sid), "reason": "SKU_NOT_FOUND", "requested": requested.get(str(sid)), "available": 0}
            for sid in details["sku_ids"]
        ]
    raise _b2b_unavailable()


MAX_BATCH = 100
LIST_PAGE_SIZE = 100


def _b2b_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"code": "B2B_UNAVAILABLE", "message": "B2B service unavailable"},
    )


def _normalize_ordering(raw: Any) -> int:
    """B2C OpenAPI ImageRef.ordering is an integer with minimum 0."""
    try:
        return max(0, int(0 if raw is None else raw))
    except (TypeError, ValueError):
        return 0


def _image_refs(images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ImageRef list: sort by B2B ordering, clamp negatives, reindex 0..n-1, mark first as main.

    Invalid / unresolvable URLs are dropped (logged) so ordering stays contiguous.
    """
    cleaned: list[dict[str, Any]] = []
    for image in images:
        public = _public_image_url(image.get("url"))
        if public is None:
            if image.get("url"):
                logger.warning("dropping invalid product image url=%r", image.get("url"))
            continue
        cleaned.append({**image, "url": public})
    ordered = sorted(
        cleaned,
        key=lambda i: (_normalize_ordering(i.get("ordering")), str(i.get("url") or "")),
    )
    refs: list[dict[str, Any]] = []
    for idx, image in enumerate(ordered):
        refs.append(
            {
                "id": image.get("id") or str(uuid5(NAMESPACE_URL, image["url"])),
                "url": image["url"],
                "alt": image.get("alt") or "",
                "ordering": idx,
                "is_main": idx == 0,
            }
        )
    return refs


def _image_ref(images: list[dict[str, Any]]) -> dict[str, Any] | None:
    """ImageRef (b2c/openapi.yaml) for the first image by ordering; None when there is no image."""
    refs = _image_refs(images)
    return refs[0] if refs else None


@dataclass
class B2BClient:
    """Local/fake B2B client used by B2C for catalog enrichment and inventory.

    Tests can replace the app dependency with a subclass that forces reserve/unreserve
    failures or returns custom enrichment payloads.
    """

    unavailable: bool = False
    catalog_api: B2BCatalogApi | None = None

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

    def category_exists(self, category_id: str) -> bool:
        self.raise_if_unavailable()
        return self.catalog().category_exists(category_id)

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

    def resolve_sku_product_id(self, db: Session, sku_id: str) -> str | None:
        """Map sku_id → product_id via local mirror or B2B GET /public/skus/{id}."""
        local = db.get(SKU, sku_id)
        if local is not None:
            return local.product_id
        remote = self.catalog().get_sku(sku_id)
        if remote is None:
            return None
        return str(remote["product_id"])

    def ensure_local_sku(self, db: Session, sku_id: str) -> dict[str, Any] | None:
        """Upsert a local Product/SKU mirror for a sellable B2B catalog variant (cart FK + order path)."""
        self.raise_if_unavailable()
        enrichment = self.enrich_skus(db, [sku_id]).get(sku_id)
        if not enrichment or enrichment.get("product_deleted") or enrichment.get("sku_missing"):
            return enrichment
        if enrichment.get("product_status") != "MODERATED":
            return enrichment
        self._upsert_local_from_enrichment(db, enrichment)
        return enrichment

    def _upsert_local_from_enrichment(self, db: Session, data: dict[str, Any]) -> None:
        product_id = str(data["product_id"])
        sku_id = str(data["sku_id"])
        product = db.get(Product, product_id)
        if product is None:
            category_id = None
            # Prefer category from a fresh B2B card when creating the mirror.
            cards = self.catalog().cart_batch_products([product_id])
            if cards:
                category_id = str(cards[0].get("category_id") or "")
                if category_id and db.get(Category, category_id) is None:
                    db.add(Category(id=category_id, name="Imported", slug=category_id[:8]))
            if not category_id:
                # Fallback stub category so the FK is satisfied.
                category_id = str(uuid5(NAMESPACE_URL, f"b2c-cat-{product_id}"))
                if db.get(Category, category_id) is None:
                    db.add(Category(id=category_id, name="Imported", slug="imported"))
            product = Product(
                id=product_id,
                category_id=category_id,
                title=data["product_title"],
                slug=str(data["product_title"]).lower().replace(" ", "-")[:80] or product_id[:8],
                status=data["product_status"],
            )
            db.add(product)
            db.flush()
            image = data.get("image")
            if image and image.get("url"):
                db.add(ProductImage(product_id=product_id, url=image["url"], ordering=0, is_main=True))
        else:
            product.status = data["product_status"]
            product.title = data["product_title"] or product.title

        sku = db.get(SKU, sku_id)
        if sku is None:
            sku = SKU(
                id=sku_id,
                product_id=product_id,
                name=data["sku_name"],
                sku_code=data.get("sku_code") or "",
                price=int(data["price"] or 0),
                active_quantity=int(data.get("active_quantity") or 0),
            )
            db.add(sku)
            db.flush()
            image = data.get("image")
            if image and image.get("url"):
                db.add(SKUImage(sku_id=sku_id, url=image["url"], ordering=0, is_main=True))
        else:
            sku.name = data["sku_name"] or sku.name
            sku.sku_code = data.get("sku_code") or sku.sku_code
            if data.get("price") is not None:
                sku.price = int(data["price"])
            sku.active_quantity = int(data.get("active_quantity") or 0)
        db.flush()

    def enrich_skus(self, db: Session, sku_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Live view of SKUs for the cart: price, stock and status come from B2B at call time.

        Local B2C rows are only an identity cache. Cart-batch returns non-deleted cards (including
        blocked / on-moderation / zero-stock) so unavailability reasons stay accurate. Catalog batch
        stays publishable-only. SKUs unknown locally are resolved via GET /public/skus/{id}.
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

        product_ids: list[str] = []
        remote_sku: dict[str, dict[str, Any]] = {}
        for sku_id in unique_ids:
            if sku_id in local:
                product_ids.append(local[sku_id].product_id)
                continue
            remote = self.catalog().get_sku(sku_id)
            if remote is not None:
                remote_sku[sku_id] = remote
                product_ids.append(str(remote["product_id"]))

        cards = (
            {c["id"]: c for c in self.catalog().cart_batch_products(list(dict.fromkeys(product_ids)))}
            if product_ids
            else {}
        )

        result: dict[str, dict[str, Any]] = {}
        for sku_id in unique_ids:
            sku = local.get(sku_id)
            product_id = sku.product_id if sku is not None else (
                str(remote_sku[sku_id]["product_id"]) if sku_id in remote_sku else None
            )
            card = cards.get(product_id) if product_id else None
            live_sku = None
            if card is not None:
                live_sku = next((s for s in card.get("skus", []) if s["id"] == sku_id), None)
            if card is not None and live_sku is not None:
                result[sku_id] = {
                    "sku_id": sku_id,
                    "live": True,
                    "sku_missing": False,
                    "sku_name": live_sku["name"],
                    "sku_code": live_sku.get("article")
                    or (sku.sku_code if sku is not None else None)
                    or sku_id,
                    "price": int(live_sku["price"]),
                    "discount": max(int(live_sku.get("discount") or 0), 0),
                    "active_quantity": int(live_sku["active_quantity"]),
                    "product_id": card["id"],
                    "product_title": card["title"],
                    "product_status": card["status"],
                    "product_deleted": False,
                    "image": _image_ref((live_sku.get("images") or []) or (card.get("images") or [])),
                }
                continue
            if sku is None:
                # Unknown to B2C and not returned by B2B — treat as gone.
                continue
            product = sku.product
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
                "product_deleted": bool(product.deleted or sku.deleted or card is None),
                "image": _image_ref(local_images),
            }
        return result

    def reserve(self, *, order_id: str, idempotency_key: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Reserves stock in B2B; the stock of record lives there, never in B2C tables."""
        self.raise_if_unavailable()
        return self.catalog().reserve(order_id=order_id, idempotency_key=idempotency_key, items=items)

    def unreserve(self, *, order_id: str, items: list[dict[str, Any]]) -> None:
        self.raise_if_unavailable()
        self.catalog().unreserve(order_id=order_id, items=items)


_default_client = B2BClient()


def get_b2b_client() -> B2BClient:
    return _default_client


def set_b2b_client(client: B2BClient) -> None:
    global _default_client
    _default_client = client
