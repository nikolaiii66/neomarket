"""US-CAT-01: public catalog and facets, with B2B as the source of truth.

B2C never reads its own product tables for the listing. The page (filters, sort, pagination and
``total_count``) comes from B2B ``GET /api/v1/public/products`` and the card data from the B2B batch endpoint.
Local tables only provide the category tree, the facet definitions (``CategoryFilter``) and the buyer-side
rating. Any B2B failure is an error (503 ``B2B_UNAVAILABLE``), never an empty catalog.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.b2b_client import B2BClient, _image_refs
from app.models import Category, CategoryFilter, Product
from app.serializers import FORBIDDEN_BUYER_SKU_FIELDS
from app.schemas import ALLOWED_SORTS, ALLOWED_SORTS_MESSAGE

DEFAULT_SORT = "popularity"

# B2C sort -> B2B public list sort. Sorts missing here are computed in B2C over the whole B2B selection.
B2B_SORTS = {
    "price_asc": "price_asc",
    "price_desc": "price_desc",
    "popularity": "popular",
    "new": "created_desc",
    "date_desc": "created_desc",
}

_FILTER_KEY = re.compile(r"^filter\[(?P<name>[a-z_]+)\](?:\[(?P<attr>[^\]]+)\])?(?P<list>\[\])?$")
# Canon deepObject: filters[brand]=Apple (flows/b2c-catalog-flows.md:67, apis/b2c/catalog/openapi.yaml:122–135).
_FILTERS_DEEP = re.compile(r"^filters\[(?P<attr>[^\]]+)\](?P<list>\[\])?$")
_FILTER_FIELDS = {"category_id", "price_min", "price_max", "seller_id", "attributes"}
# Reserved query keys that must not be treated as flat facet attribute shortcuts.
_RESERVED_QUERY_KEYS = {
    "category_id",
    "search",
    "q",
    "sort",
    "limit",
    "offset",
    "page",
    "price_min",
    "price_max",
    "min_price",
    "max_price",
    "seller_id",
    "filters",
}


def _bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": "INVALID_REQUEST", "message": message})


# Keep Unicode letters so Cyrillic characteristic names stay distinct when matching/forwarding.
# OpenAPI filter keys are English (filters[brand]); canon examples use "Бренд" — alias both to one key.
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
    key = re.sub(r"[^\w]+", "_", value.strip().casefold(), flags=re.UNICODE).strip("_")
    return _CHARACTERISTIC_KEY_ALIASES.get(key, key)


def _norm_value(value: str) -> str:
    return value.strip().casefold()


@dataclass
class CatalogFilter:
    """The published ``CatalogFilter`` object (b2c/openapi.yaml), sent as ``filter[...]`` deepObject."""

    category_id: str | None = None
    price_min: int | None = None
    price_max: int | None = None
    seller_id: str | None = None
    attributes: dict[str, list[str]] = field(default_factory=dict)
    # Flat ``x=v`` candidates: applied only when ``x`` is a known facet attr for the category.
    flat_attributes: dict[str, list[str]] = field(default_factory=dict)

    def to_b2b_params(self) -> list[tuple[str, str]]:
        params: list[tuple[str, str]] = []
        if self.category_id:
            params.append(("category_id", self.category_id))
        if self.price_min is not None:
            params.append(("min_price", str(self.price_min)))
        if self.price_max is not None:
            params.append(("max_price", str(self.price_max)))
        if self.seller_id:
            params.append(("seller_id", self.seller_id))
        for key, values in self.attributes.items():
            params.extend((f"filters[{key}]", value) for value in values)
        return params

def _parse_uuid(raw: str, name: str) -> str:
    try:
        return str(UUID(raw))
    except ValueError:
        raise _bad_request(f"{name} must be a UUID") from None


def _parse_price(raw: str, name: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise _bad_request(f"{name} must be a non-negative integer") from None
    if value < 0:
        raise _bad_request(f"{name} must be a non-negative integer")
    return value


def _merge_attribute(attributes: dict[str, list[str]], name: str, value: str) -> None:
    if not name.strip():
        raise _bad_request("Attribute filter requires a name")
    attributes.setdefault(name, []).append(value)


def _merge_json_filters(attributes: dict[str, list[str]], raw: str) -> None:
    """Canon facets: ``filters={"brand":["Apple"]}`` (apis/b2c/catalog/openapi.yaml:660–690)."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _bad_request("filters must be valid JSON object") from exc
    if not isinstance(data, dict):
        raise _bad_request("filters JSON must be an object")
    for name, value in data.items():
        if isinstance(value, list):
            for item in value:
                _merge_attribute(attributes, str(name), str(item))
        elif value is None:
            continue
        else:
            _merge_attribute(attributes, str(name), str(value))


def parse_catalog_filter(
    query_items: list[tuple[str, str]], *, allow_flat_attributes: bool = False
) -> CatalogFilter:
    """Merge all catalog filter forms into one ``CatalogFilter``.

    Accepted shapes (canon + protocols):
    - ``filter[attributes][x]=v`` / ``filter[price_min]=…`` (protocols deepObject)
    - ``filters[x]=v`` (canon deepObject, ``flows/b2c-catalog-flows.md:67``)
    - ``filters=<JSON>`` (canon facets OpenAPI)
    - flat ``x=v`` when ``allow_flat_attributes=True`` — stored as candidates; only known
      facet attribute names for the category become real filters (see
      ``materialize_flat_attributes``). Canonical forms still accept unknown names.
    """
    flat: dict[str, str] = {}
    obj: dict[str, str] = {}
    attributes: dict[str, list[str]] = {}
    flat_attributes: dict[str, list[str]] = {}
    for key, value in query_items:
        if key in {"category_id", "price_min", "price_max", "seller_id"}:
            flat[key] = value
            continue
        if key in {"min_price", "max_price"}:
            flat["price_min" if key == "min_price" else "price_max"] = value
            continue
        if key == "filters":
            _merge_json_filters(attributes, value)
            continue
        deep = _FILTERS_DEEP.match(key)
        if deep:
            _merge_attribute(attributes, deep["attr"], value)
            continue
        if key.startswith("filter["):
            match = _FILTER_KEY.match(key)
            if not match or match["name"] not in _FILTER_FIELDS:
                raise _bad_request(f"Unknown filter parameter: {key}")
            name, attr = match["name"], match["attr"]
            if name == "attributes":
                if not attr:
                    raise _bad_request(
                        "filter[attributes] requires an attribute name: filter[attributes][color]=red"
                    )
                _merge_attribute(attributes, attr, value)
            elif attr or match["list"]:
                raise _bad_request(f"{key} does not accept nested values")
            else:
                obj[name] = value
            continue
        if allow_flat_attributes and key not in _RESERVED_QUERY_KEYS and not key.startswith("filter"):
            # Facets OpenAPI flat form (brand=Apple). Unknown keys stay candidates until
            # materialize_flat_attributes checks them against known facet names.
            _merge_attribute(flat_attributes, key, value)
    merged = {**flat, **obj}
    return CatalogFilter(
        category_id=_parse_uuid(merged["category_id"], "category_id") if "category_id" in merged else None,
        price_min=_parse_price(merged["price_min"], "price_min") if "price_min" in merged else None,
        price_max=_parse_price(merged["price_max"], "price_max") if "price_max" in merged else None,
        seller_id=_parse_uuid(merged["seller_id"], "seller_id") if "seller_id" in merged else None,
        attributes={k: [v for v in vs if v.strip()] for k, vs in attributes.items() if any(v.strip() for v in vs)},
        flat_attributes={
            k: [v for v in vs if v.strip()] for k, vs in flat_attributes.items() if any(v.strip() for v in vs)
        },
    )


def _known_facet_attribute_keys_from_filters(filters: list[CategoryFilter]) -> set[str]:
    keys: set[str] = set()
    for filt in filters:
        keys.add(_norm_key(filt.slug or ""))
        keys.add(_norm_key(filt.name or ""))
    return keys - {""}


def _known_facet_attribute_keys_from_cards(cards: list[dict[str, Any]]) -> set[str]:
    keys: set[str] = set()
    for card in cards:
        for c in card.get("characteristics", []):
            keys.add(_norm_key(str(c.get("name") or "")))
        for sku in card.get("skus", []):
            for c in sku.get("characteristics", []):
                keys.add(_norm_key(str(c.get("name") or "")))
    return keys - {""}


def _category_pool_cards(
    db: Session,
    b2b: B2BClient,
    catalog_filter: CatalogFilter,
    *,
    search: str | None = None,
) -> list[dict[str, Any]]:
    """Visible cards for category/price/seller (no attribute filters) — same pool facets use."""
    base = CatalogFilter(
        category_id=catalog_filter.category_id,
        price_min=catalog_filter.price_min,
        price_max=catalog_filter.price_max,
        seller_id=catalog_filter.seller_id,
        attributes={},
    )
    params = base.to_b2b_params()
    if search:
        params.append(("search", search))
    ids = b2b.list_all_public_product_ids(params)
    cards = b2b.batch_public_products(ids)
    return [
        cards[pid]
        for pid in ids
        if pid in cards and _is_storefront_visible(cards[pid])
    ]


def materialize_flat_attributes(
    db: Session,
    b2b: B2BClient,
    catalog_filter: CatalogFilter,
    *,
    search: str | None = None,
    known_keys: set[str] | None = None,
) -> CatalogFilter:
    """Promote flat ``x=v`` into ``attributes`` only when ``x`` is a known facet attribute.

    Known names = CategoryFilter slug/name for the category, or (B2B-only) characteristic
    names present in the category selection — same names facets expose. Comparison uses
    ``_norm_key`` (Cyrillic aliases like brand/бренд). Unknown flat keys are ignored.
    Canonical ``filters[x]`` / JSON / ``filter[attributes][x]`` are unchanged.
    """
    if not catalog_filter.flat_attributes:
        return catalog_filter
    known = known_keys
    if known is None:
        known = set()
        if catalog_filter.category_id:
            filters = list(
                db.scalars(
                    select(CategoryFilter).where(
                        CategoryFilter.category_id == catalog_filter.category_id
                    )
                ).all()
            )
            if filters:
                known = _known_facet_attribute_keys_from_filters(filters)
            else:
                known = _known_facet_attribute_keys_from_cards(
                    _category_pool_cards(db, b2b, catalog_filter, search=search)
                )
    attributes = dict(catalog_filter.attributes)
    for name, values in catalog_filter.flat_attributes.items():
        if _norm_key(name) in known:
            for value in values:
                _merge_attribute(attributes, name, value)
    catalog_filter.attributes = {
        k: [v for v in vs if v.strip()] for k, vs in attributes.items() if any(v.strip() for v in vs)
    }
    catalog_filter.flat_attributes = {}
    return catalog_filter

def _require_category(db: Session, b2b: B2BClient, category_id: str) -> Category | None:
    """Category existence is decided by B2B (split DBs). Local row is optional (name/facets)."""
    if not b2b.category_exists(category_id):
        raise HTTPException(
            status_code=404,
            detail={"code": "NOT_FOUND", "message": f"Category with id {category_id} not found"},
        )
    return db.get(Category, category_id)


def _clean_search(search: str | None) -> str | None:
    if search is None:
        return None
    trimmed = search.strip()
    if len(trimmed) < 4:
        raise _bad_request("Search query must be at least 3 characters")
    return trimmed


def _available_skus(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in card.get("skus", []) if int(s.get("active_quantity") or 0) > 0]


def _sku_list_price(sku: dict[str, Any]) -> int:
    """B2B ``price`` is the pre-discount list price (canon ``flows/b2b-flows.md:190–196``)."""
    return int(sku["price"])


def _sku_discount(sku: dict[str, Any]) -> int:
    return max(int(sku.get("discount") or 0), 0)


def _sku_current_price(sku: dict[str, Any]) -> int:
    """Buyer-facing current price: ``max(price − discount, 0)`` (``b2c-catalog-flows.md:333–339``)."""
    return max(_sku_list_price(sku) - _sku_discount(sku), 0)


def _price_anchor(skus: list[dict[str, Any]], *, allow_oos: bool = False) -> dict[str, Any] | None:
    """SKU that defines card min_price/old_price: cheapest in-stock by *current* (after discount) price."""
    in_stock = [s for s in skus if int(s.get("active_quantity") or s.get("available_quantity") or 0) > 0]
    pool = in_stock if in_stock else (skus if allow_oos else [])
    if not pool:
        return None
    return min(pool, key=_sku_current_price)


def _card_min_price(card: dict[str, Any]) -> int | None:
    prices = [_sku_current_price(s) for s in _available_skus(card)]
    return min(prices) if prices else None


def _card_discount(card: dict[str, Any]) -> int:
    # Sort-by-discount ranks by the largest available SKU discount (existing CAT-01 behavior).
    return max((_sku_discount(s) for s in _available_skus(card)), default=0)


def _strikethrough_price(sku: dict[str, Any]) -> int | None:
    """Strikethrough = B2B list ``price`` when discount > 0; otherwise absent."""
    discount = _sku_discount(sku)
    return _sku_list_price(sku) if discount > 0 else None


def _serialize_card(
    card: dict[str, Any],
    category: Category | None,
    rating: float,
    *,
    allow_oos: bool = False,
) -> dict[str, Any] | None:
    anchor = _price_anchor(card.get("skus", []), allow_oos=allow_oos)
    if anchor is None:
        return None
    min_price = _sku_current_price(anchor)
    discount = _sku_discount(anchor)
    has_stock = bool(_available_skus(card))
    images = _image_refs(
        [{"url": i["url"], "ordering": i.get("ordering", 0), "id": i.get("id"), "alt": i.get("alt")} for i in card.get("images", [])]
    )
    return {
        "id": card["id"],
        "name": card["title"],
        "title": card["title"],
        "slug": card.get("slug", ""),
        "min_price": min_price,
        "price": min_price,
        "old_price": _strikethrough_price(anchor),
        "discount": discount,
        "has_stock": has_stock,
        "in_stock": has_stock,
        "is_in_cart": False,
        "rating": rating,
        "reviews_count": 0,
        "images": images,
        "image": images[0]["url"] if images else "",
        "category": {
            "id": card["category_id"],
            "name": category.name if category else "",
            "parent_id": category.parent_id if category else None,
            "level": 0,
            "path": [category.name] if category else [],
        },
        "seller": {"id": card["seller_id"], "display_name": "Seller"},
    }


def _sku_out(sku: dict[str, Any]) -> dict[str, Any]:
    """CatalogSku (b2c/openapi.yaml) from a B2B SKU; seller-internal fields are never copied."""
    images = _image_refs(
        [
            {"url": i["url"], "ordering": i.get("ordering", 0), "id": i.get("id"), "alt": i.get("alt")}
            for i in sku.get("images", [])
        ]
    )
    current = _sku_current_price(sku)
    discount = _sku_discount(sku)
    available = max(int(sku.get("active_quantity") or 0), 0)
    characteristics = [{"name": c["name"], "value": c["value"]} for c in sku.get("characteristics", [])]
    payload = {
        "id": sku["id"],
        "name": sku["name"],
        "sku_code": sku.get("article") or sku["id"],
        "price": current,
        "old_price": _strikethrough_price(sku),
        "discount": discount,
        "available_quantity": available,
        "active_quantity": available,
        "in_stock": available > 0,
        "attributes": {c["name"]: c["value"] for c in characteristics},
        "characteristics": characteristics,
        "images": images,
        "image": images[0]["url"] if images else None,
    }
    assert FORBIDDEN_BUYER_SKU_FIELDS.isdisjoint(payload)
    return payload


def get_product_card(db: Session, b2b: B2BClient, product_id: str) -> dict[str, Any]:
    """Buyer product card built from the live B2B card (not from B2C tables).

    Fully out-of-stock moderated products still open (``has_stock=false``); list cards omit them.
    """
    card = b2b.get_public_product(product_id)
    if card is None or card.get("status") != "MODERATED":
        raise HTTPException(
            status_code=404, detail={"code": "NOT_FOUND", "message": "Product not found"}
        )
    category = _categories(db, {card["category_id"]}).get(card["category_id"])
    base = _serialize_card(
        card,
        category,
        _ratings(db, [card["id"]]).get(card["id"], 0.0),
        allow_oos=True,
    )
    if base is None:
        raise HTTPException(
            status_code=404, detail={"code": "NOT_FOUND", "message": "Product not found"}
        )
    # Unavailable SKUs stay in the card (marked in_stock=false); price/discount follow the anchor SKU.
    skus = [_sku_out(s) for s in card.get("skus", [])]
    characteristics = [{"name": c["name"], "value": c["value"]} for c in card.get("characteristics", [])]
    return {
        **base,
        "description": card["description"],
        "status": card["status"],
        "attributes": {c["name"]: c["value"] for c in characteristics},
        "characteristics": characteristics,
        "skus": skus,
    }


def _ratings(db: Session, product_ids: list[str]) -> dict[str, float]:
    if not product_ids:
        return {}
    rows = db.execute(select(Product.id, Product.rating).where(Product.id.in_(product_ids))).all()
    return {pid: float(rating or 0.0) for pid, rating in rows}


def _categories(db: Session, category_ids: set[str]) -> dict[str, Category]:
    if not category_ids:
        return {}
    return {c.id: c for c in db.scalars(select(Category).where(Category.id.in_(category_ids))).all()}


def _is_storefront_visible(card: dict[str, Any]) -> bool:
    """Same visibility as B2B catalog / reference batch: MODERATED, not deleted, ≥1 in-stock SKU.

    Re-checked after batch so a status/stock change between list and card read cannot leak a hidden product.
    """
    if card.get("status") != "MODERATED" or card.get("deleted"):
        return False
    return any(int(s.get("active_quantity") or 0) > 0 for s in card.get("skus", []))


def _attribute_synonyms(db: Session, category_id: str | None) -> dict[str, set[str]]:
    """Facet key → every characteristic key it stands for (CategoryFilter ``slug`` and ``name``).

    A directory facet may be keyed by a slug that differs from the characteristic name products
    carry (``storage`` vs «Встроенная память»). Counting, the listing and cross-facet counts all
    resolve a selected key through this map, so a counted product is also a shown product.
    """
    if not category_id:
        return {}
    synonyms: dict[str, set[str]] = {}
    for filt in db.scalars(select(CategoryFilter).where(CategoryFilter.category_id == category_id)).all():
        keys = {_norm_key(filt.slug or ""), _norm_key(filt.name or "")} - {""}
        merged = set(keys)
        for key in keys:
            merged |= synonyms.get(key, set())
        for key in merged:
            synonyms[key] = merged
    return synonyms


def _card_matches_attributes(
    card: dict[str, Any],
    attributes: dict[str, list[str]],
    synonyms: dict[str, set[str]] | None = None,
) -> bool:
    """Honor selected characteristics (OpenAPI ``filter[attributes][name]=value`` deepObject form)."""
    if not attributes:
        return True
    pairs = _card_pairs(card)
    for name, values in attributes.items():
        key = _norm_key(name)
        keys = (synonyms or {}).get(key, {key})
        wanted = {_norm_value(v) for v in values if v.strip()}
        if wanted and not any((k, val) in pairs for k in keys for val in wanted):
            return False
    return True


def list_catalog_products(
    db: Session,
    b2b: B2BClient,
    *,
    catalog_filter: CatalogFilter,
    sort: str | None,
    search: str | None,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    if sort and sort not in ALLOWED_SORTS:
        raise _bad_request(ALLOWED_SORTS_MESSAGE)
    search = _clean_search(search)
    if catalog_filter.category_id:
        _require_category(db, b2b, catalog_filter.category_id)
    catalog_filter = materialize_flat_attributes(db, b2b, catalog_filter, search=search)
    sort = sort or DEFAULT_SORT
    synonyms = _attribute_synonyms(db, catalog_filter.category_id)
    selected = catalog_filter.attributes

    # Characteristic filters are matched here (facet key → slug/name synonyms), never by B2B alone:
    # B2B compares one name, so a product counted by the facet could be dropped before pagination.
    params = CatalogFilter(
        category_id=catalog_filter.category_id,
        price_min=catalog_filter.price_min,
        price_max=catalog_filter.price_max,
        seller_id=catalog_filter.seller_id,
    ).to_b2b_params()
    if search:
        params.append(("search", search))

    def _shown(card: dict[str, Any] | None) -> bool:
        return card is not None and _is_storefront_visible(card) and _card_matches_attributes(card, selected, synonyms)

    if sort in B2B_SORTS and selected:
        all_ids = b2b.list_all_public_product_ids([*params, ("sort", B2B_SORTS[sort])])
        all_cards = b2b.batch_public_products(all_ids)
        visible = [all_cards[pid] for pid in all_ids if _shown(all_cards.get(pid))]
        total = len(visible)
        ordered_cards = visible[offset : offset + limit]
    elif sort in B2B_SORTS:
        # Fast path: one B2B page. If any id disappears in batch (status/stock race), fall back to a
        # full list→batch→filter→paginate pass so pages never overlap and total_count matches visible.
        page = b2b.list_public_products(
            [
                *params,
                ("sort", B2B_SORTS[sort]),
                ("limit", str(limit)),
                ("offset", str(offset)),
            ]
        )
        total = int(page["total_count"])
        page_ids = [item["id"] for item in page["items"]]
        cards = b2b.batch_public_products(page_ids) if page_ids else {}
        ordered_cards = []
        dropped = False
        for pid in page_ids:
            card = cards.get(pid)
            if _shown(card):
                ordered_cards.append(card)
            else:
                dropped = True
        if dropped:
            all_ids = b2b.list_all_public_product_ids([*params, ("sort", B2B_SORTS[sort])])
            all_cards = b2b.batch_public_products(all_ids)
            visible = [all_cards[pid] for pid in all_ids if _shown(all_cards.get(pid))]
            total = len(visible)
            ordered_cards = visible[offset : offset + limit]
    else:
        # rating lives in B2C and discount is a SKU field B2B cannot sort by: rank the whole B2B selection here.
        all_ids = b2b.list_all_public_product_ids(params)
        cards = b2b.batch_public_products(all_ids)
        ratings = _ratings(db, list(cards))
        ranked = [cards[pid] for pid in all_ids if _shown(cards.get(pid))]
        key = (
            (lambda c: ratings.get(c["id"], 0.0))
            if sort == "rating"
            else (lambda c: _card_discount(c))
        )
        ranked.sort(key=key, reverse=True)
        total = len(ranked)
        ordered_cards = ranked[offset : offset + limit]

    ratings = _ratings(db, [c["id"] for c in ordered_cards])
    categories = _categories(db, {c["category_id"] for c in ordered_cards})
    items = [
        item
        for item in (
            _serialize_card(c, categories.get(c["category_id"]), ratings.get(c["id"], 0.0))
            for c in ordered_cards
        )
        if item is not None
    ]
    return {"items": items, "total_count": total, "limit": limit, "offset": offset}


def _card_pairs(card: dict[str, Any]) -> set[tuple[str, str]]:
    pairs = {(_norm_key(c["name"]), _norm_value(c["value"])) for c in card.get("characteristics", [])}
    for sku in card.get("skus", []):
        pairs |= {(_norm_key(c["name"]), _norm_value(c["value"])) for c in sku.get("characteristics", [])}
    return pairs


def _facet_defs_from_cards(cards: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    """Build facet name → values from visible product characteristics when local CategoryFilter is empty."""
    buckets: dict[str, dict[str, str]] = {}
    for card in cards:
        for name, value in (
            (c["name"], c["value"])
            for c in card.get("characteristics", [])
        ):
            key = _norm_key(name)
            if not key:
                continue
            buckets.setdefault(key, {})
            # Keep first-seen display casing for the value.
            buckets[key].setdefault(_norm_value(value), value)
        for sku in card.get("skus", []):
            for name, value in ((c["name"], c["value"]) for c in sku.get("characteristics", [])):
                key = _norm_key(name)
                if not key:
                    continue
                buckets.setdefault(key, {})
                buckets[key].setdefault(_norm_value(value), value)
    return [(name, list(values.values())) for name, values in sorted(buckets.items())]


def get_facets(
    db: Session,
    b2b: B2BClient,
    *,
    category_id: str,
    catalog_filter: CatalogFilter,
    search: str | None = None,
) -> dict[str, Any]:
    """Facet counters with disjunctive semantics for the selected attribute.

    Canon example ``filters[brand]=Apple`` still shows non-zero Samsung/Xiaomi counts
    (``flows/b2c-catalog-flows.md:154–174``): counters for attribute X use the selection with
    every filter *except* X; other attributes keep all filters including X.
    """
    _require_category(db, b2b, category_id)
    search = _clean_search(search)
    # Align flat filter with category_id used for this facets request.
    catalog_filter.category_id = category_id

    filters = list(
        db.scalars(
            select(CategoryFilter)
            .where(CategoryFilter.category_id == category_id)
            .options(selectinload(CategoryFilter.values))
        ).all()
    )

    # Pull the category/price/seller pool without attributes so we can re-apply attrs per facet.
    # Also used to learn known flat-attribute names when there is no local CategoryFilter.
    pool = _category_pool_cards(db, b2b, catalog_filter, search=search)
    if filters:
        known = _known_facet_attribute_keys_from_filters(filters)
    else:
        known = _known_facet_attribute_keys_from_cards(pool)
    catalog_filter = materialize_flat_attributes(
        db, b2b, catalog_filter, search=search, known_keys=known
    )

    synonyms = _attribute_synonyms(db, category_id)

    def _pairs_for(attrs: dict[str, list[str]]) -> list[set[tuple[str, str]]]:
        matched = [c for c in pool if _card_matches_attributes(c, attrs, synonyms)]
        return [_card_pairs(card) for card in matched]

    filter_meta: list[dict[str, Any]] = []
    facets: list[dict[str, Any]] = []
    if filters:
        defs = [
            (filt.slug or filt.name, [v.value for v in filt.values], filt)
            for filt in filters
        ]
        for name, values, filt in defs:
            filter_meta.append(
                {"id": filt.id, "name": filt.name, "type": filt.filter_type, "value": values}
            )
            keys = {_norm_key(filt.slug or ""), _norm_key(filt.name)} - {""}
            attrs_except = {
                k: v for k, v in catalog_filter.attributes.items() if _norm_key(k) not in keys
            }
            pairs_by_product = _pairs_for(attrs_except)
            facets.append(
                {
                    "name": name,
                    "values": [
                        {
                            "value": value,
                            "count": sum(
                                1
                                for pairs in pairs_by_product
                                if any((key, _norm_value(value)) in pairs for key in keys)
                            ),
                        }
                        for value in values
                    ],
                }
            )
    else:
        # B2B-only category (no local CategoryFilter): facet *values* from the full pool;
        # counters stay disjunctive via attrs_except (same as CategoryFilter branch).
        for name, values in _facet_defs_from_cards(pool):
            keys = {name}
            attrs_except = {
                k: v for k, v in catalog_filter.attributes.items() if _norm_key(k) not in keys
            }
            pairs_by_product = _pairs_for(attrs_except)
            facets.append(
                {
                    "name": name,
                    "values": [
                        {
                            "value": value,
                            "count": sum(
                                1
                                for pairs in pairs_by_product
                                if any((key, _norm_value(value)) in pairs for key in keys)
                            ),
                        }
                        for value in values
                    ],
                }
            )
    return {"category_id": category_id, "filters": filter_meta, "facets": facets}