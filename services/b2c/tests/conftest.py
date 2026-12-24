from __future__ import annotations

import re
import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_access_token
from app.b2b_client import B2BClient, set_b2b_client
from app.db import Base, get_db
from app.main import app
from app.models import (
    Address,
    Buyer,
    CartItem,
    Category,
    CategoryFilter,
    FilterValue,
    PaymentMethod,
    Product,
    ProductCharacteristic,
    ProductFilterValue,
    ProductImage,
    SKU,
    SKUImage,
)


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()


class FakeB2BCatalog:
    """In-memory B2B storefront: POST /api/v1/public/products/batch semantics.

    By default it mirrors the products in the test DB. Tests that need to prove the cart reads *live* B2B
    data change prices/stock/status here, leaving the B2C tables untouched. Like the real B2B it returns
    only visible products (MODERATED, not deleted, at least one SKU in stock) unless ``expose_hidden``.
    """

    def __init__(self, db_session):
        self.db = db_session
        self.prices: dict[str, int] = {}
        self.stock: dict[str, int] = {}
        self.statuses: dict[str, str] = {}
        self.removed_skus: set[str] = set()
        # Products/SKUs that exist only in B2B (not mirrored in the B2C test DB).
        self.remote_products: dict[str, dict] = {}
        self.remote_skus: dict[str, dict] = {}
        # Categories that exist only in B2B (split DBs from B2C local Category rows).
        self.remote_categories: set[str] = set()
        self.unavailable = False
        self.expose_hidden = False
        self.calls: list[list[str]] = []
        self.list_calls: list[list[tuple[str, str]]] = []
        self.card_calls: list[str] = []
        self.reserve_calls: list[dict] = []
        self.unreserve_calls: list[dict] = []
        self.reserve_outage = False
        self.fail_unreserve = False
        self.before_reserve = None
        self._reserve_results: dict[str, dict] = {}
        # Units held per reserve call, oldest first (mirrors B2B reservation lots).
        self._lots: list[dict] = []
        self._released_keys: set[str] = set()
        self._stock_lock = threading.Lock()

    @property
    def _order_holds(self) -> dict[str, dict[str, int]]:
        """``{order_id: {sku_id: held units}}`` over all reserves of the order."""
        totals: dict[str, dict[str, int]] = {}
        for lot in self._lots:
            order = totals.setdefault(lot["order_id"], {})
            order[lot["sku_id"]] = order.get(lot["sku_id"], 0) + lot["qty"]
        return totals

    def add_hold(self, order_id, sku_id, qty, key=None):
        """Units B2B already holds for the order, without touching the stock counters."""
        self._lots.append({"order_id": order_id, "key": key or str(uuid.uuid4()), "sku_id": sku_id, "qty": qty})

    def expire_reserve_key(self, idempotency_key):
        """B2B forgot the stored answer of this key (TTL); the units it took may still be held."""
        self._reserve_results.pop(idempotency_key, None)

    def _stock_session(self):
        """Short-lived session on the same bind — safe when another thread holds ``self.db``."""
        return sessionmaker(bind=self.db.get_bind(), autoflush=False, autocommit=False)()

    def register_remote_variant(self, *, product_id: str | None = None, sku_id: str | None = None, **sku_fields):
        """Register a storefront product+SKU that is not present in the B2C tables."""
        import uuid as _uuid

        product_id = product_id or str(_uuid.uuid4())
        sku_id = sku_id or str(_uuid.uuid4())
        sku = {
            "id": sku_id,
            "product_id": product_id,
            "name": sku_fields.get("name", "Remote SKU"),
            "price": sku_fields.get("price", 1500),
            "discount": 0,
            "stock_quantity": sku_fields.get("stock", 5),
            "active_quantity": sku_fields.get("stock", 5),
            "article": sku_fields.get("article", "REMOTE"),
            "images": sku_fields.get("images", [{"id": str(_uuid.uuid4()), "url": "/s3/remote.jpg", "ordering": 0}]),
            "characteristics": sku_fields.get("sku_characteristics", []),
        }
        card = {
            "id": product_id,
            "seller_id": str(_uuid.uuid4()),
            "category_id": sku_fields.get("category_id", str(_uuid.uuid4())),
            "title": sku_fields.get("title", "Remote Phone"),
            "slug": "remote-phone",
            "description": "",
            "status": sku_fields.get("status", "MODERATED"),
            "images": sku["images"],
            "characteristics": sku_fields.get("characteristics", []),
            "skus": [sku],
            "created_at": "2024-01-01T00:00:00+00:00",
            "updated_at": "2024-01-01T00:00:00+00:00",
        }
        self.remote_products[product_id] = card
        self.remote_skus[sku_id] = sku
        return card, sku

    def _card(self, product):
        status = self.statuses.get(product.id, product.status)
        skus = [
            {
                "id": sku.id,
                "product_id": product.id,
                "name": sku.name,
                "price": self.prices.get(sku.id, sku.price),
                "discount": (sku.old_price - sku.price) if sku.old_price and sku.old_price > sku.price else 0,
                "stock_quantity": self.stock.get(sku.id, sku.active_quantity),
                "active_quantity": self.stock.get(sku.id, sku.active_quantity),
                "article": sku.sku_code,
                "images": [{"id": i.id, "url": i.url, "ordering": i.ordering} for i in sku.images],
                "characteristics": [
                    {"id": c.id, "name": c.name, "value": c.value} for c in sku.characteristics
                ],
            }
            for sku in product.skus
            if not sku.deleted and sku.id not in self.removed_skus
        ]
        visible = (
            status == "MODERATED"
            and not product.deleted
            and any(s["active_quantity"] > 0 for s in skus)
        )
        card = {
            "id": product.id,
            "seller_id": product.seller_id,
            "category_id": product.category_id,
            "title": product.title,
            "slug": product.slug,
            "description": product.description,
            "status": status,
            "images": [{"id": i.id, "url": i.url, "ordering": i.ordering} for i in product.images],
            "characteristics": [
                {"id": c.id, "name": c.name, "value": c.value} for c in product.characteristics
            ],
            "skus": skus,
            "created_at": product.created_at.isoformat(),
            "updated_at": product.updated_at.isoformat(),
        }
        return card, visible

    def get_product(self, product_id):
        """Mirrors B2B GET /public/products/{id}: moderated non-deleted card (OOS allowed); else None (404).

        Catalog list still requires stock via ``_card`` visibility; deep links open OOS cards.
        """
        self.card_calls.append(product_id)
        self._fail_if_unavailable()
        self.db.expire_all()
        product = self.db.get(Product, product_id)
        if product is None or product.deleted:
            return None
        card, _visible = self._card(product)
        if card.get("status") != "MODERATED":
            return None
        return card

    def reserve(self, *, order_id, idempotency_key, items):
        """Mirrors B2B POST /inventory/reserve: all-or-nothing, summed per SKU, idempotent by key.

        Stock lives in the B2B mirror (the test DB / ``stock`` overrides), so tests observe the real effect
        of a checkout on B2B stock. Like real B2B it checks blocked/deleted products and the available balance,
        but not moderation status (that is B2C's job).
        """
        self.reserve_calls.append({"order_id": order_id, "idempotency_key": idempotency_key, "items": items})
        self._fail_if_unavailable()
        if self.reserve_outage:
            from fastapi import HTTPException

            raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "reserve down"})
        if self.before_reserve:
            self.before_reserve()
        if idempotency_key in self._released_keys:
            return {"reserved": False, "released": True, "code": "RESERVE_RELEASED"}
        if idempotency_key in self._reserve_results:
            return self._reserve_results[idempotency_key]
        self.db.expire_all()
        requested: dict[str, int] = {}
        for item in items:
            requested[item["sku_id"]] = requested.get(item["sku_id"], 0) + int(item["quantity"])
        problems = []
        for sku_id, qty in requested.items():
            sku = self.db.get(SKU, sku_id)
            remote = self.remote_skus.get(sku_id)
            if (sku is None or sku.deleted) and remote is None:
                problems.append({"sku_id": sku_id, "reason": "SKU_NOT_FOUND", "requested": qty, "available": 0})
                continue
            if sku is not None:
                product = self.db.get(Product, sku.product_id)
                status = self.statuses.get(product.id, product.status)
                available = self.stock.get(sku_id, sku.active_quantity)
                deleted = product.deleted
                product_id = product.id
            else:
                card = self.remote_products.get(remote["product_id"], {})
                product_id = remote["product_id"]
                status = self.statuses.get(product_id, card.get("status", "MODERATED"))
                available = self.stock.get(sku_id, int(remote.get("active_quantity") or 0))
                deleted = False
            if deleted or status in {"BLOCKED", "HARD_BLOCKED"}:
                problems.append(
                    {"sku_id": sku_id, "reason": "PRODUCT_BLOCKED", "requested": qty, "available": available}
                )
            elif available < qty:
                problems.append(
                    {"sku_id": sku_id, "reason": "INSUFFICIENT_STOCK", "requested": qty, "available": available}
                )
        if problems:
            return {"reserved": False, "failed_items": problems}
        with self._stock_lock:
            stock_db = self._stock_session()
            try:
                for sku_id, qty in requested.items():
                    sku = stock_db.get(SKU, sku_id)
                    remote = self.remote_skus.get(sku_id)
                    if sku_id in self.stock:
                        self.stock[sku_id] -= qty
                    elif sku is not None:
                        sku.active_quantity -= qty
                    elif remote is not None:
                        remote["active_quantity"] = int(remote.get("active_quantity") or 0) - qty
                    if sku is not None:
                        sku.reserved_quantity += qty
                    self._lots.append(
                        {"order_id": order_id, "key": idempotency_key, "sku_id": sku_id, "qty": qty}
                    )
                stock_db.commit()
            finally:
                stock_db.close()
            try:
                self.db.expire_all()
            except Exception:
                pass
        result = {"reserved": True}
        self._reserve_results[idempotency_key] = result
        return result

    def order_holds(self, order_id):
        """Mirrors B2B GET /inventory/orders/{id}/holds."""
        self._fail_if_unavailable()
        holds: dict[str, dict[str, int]] = {}
        for lot in self._lots:
            if lot["order_id"] == order_id and lot["qty"] > 0:
                lines = holds.setdefault(lot["key"], {})
                lines[lot["sku_id"]] = lines.get(lot["sku_id"], 0) + lot["qty"]
        return holds

    def unreserve(self, *, order_id, items, reserve_key=None):
        """By key: frees exactly that reserve and closes the key (also an unknown one). Without a key:
        frees everything held for the order (the client contract of a cancel)."""
        call = {"order_id": order_id, "items": items}
        if reserve_key is not None:
            call["reserve_key"] = reserve_key
        self.unreserve_calls.append(call)
        self._fail_if_unavailable()
        if self.fail_unreserve:
            from fastapi import HTTPException

            raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "unreserve down"})
        with self._stock_lock:
            lots = [
                lot
                for lot in self._lots
                if lot["order_id"] == order_id and (reserve_key is None or lot["key"] == reserve_key)
            ]
            for key in {lot["key"] for lot in lots} | ({reserve_key} if reserve_key is not None else set()):
                self._reserve_results.pop(key, None)
                self._released_keys.add(key)
            stock_db = self._stock_session()
            try:
                for lot in lots:
                    qty, lot["qty"] = lot["qty"], 0
                    sku = stock_db.get(SKU, lot["sku_id"])
                    if sku is not None:
                        sku.reserved_quantity -= qty
                    if lot["sku_id"] in self.stock:
                        self.stock[lot["sku_id"]] += qty
                    elif sku is not None:
                        sku.active_quantity += qty
                stock_db.commit()
            finally:
                stock_db.close()
            try:
                self.db.expire_all()
            except Exception:
                pass

    def _fail_if_unavailable(self):
        from fastapi import HTTPException

        if self.unavailable:
            raise HTTPException(status_code=503, detail={"code": "B2B_UNAVAILABLE", "message": "down"})

    def batch_products(self, product_ids):
        """Catalog batch: publishable cards only (MODERATED + in-stock), matching B2B POST /products/batch."""
        self.calls.append(list(product_ids))
        self._fail_if_unavailable()
        cards = []
        for product_id in dict.fromkeys(product_ids):
            if product_id in self.remote_products:
                card = self.remote_products[product_id]
                if self.expose_hidden or (
                    card.get("status") == "MODERATED"
                    and any(int(s.get("active_quantity") or 0) > 0 for s in card.get("skus") or [])
                ):
                    cards.append(card)
                continue
            self.db.expire_all()
            product = self.db.get(Product, product_id)
            if product is None or product.deleted:
                continue
            card, visible = self._card(product)
            if visible or self.expose_hidden:
                cards.append(card)
        return cards

    def cart_batch_products(self, product_ids):
        """Cart enrichment batch: non-deleted cards (blocked / OOS / on-moderation included)."""
        self.calls.append(list(product_ids))
        self._fail_if_unavailable()
        cards = []
        for product_id in dict.fromkeys(product_ids):
            if product_id in self.remote_products:
                cards.append(self.remote_products[product_id])
                continue
            self.db.expire_all()
            product = self.db.get(Product, product_id)
            if product is None or product.deleted:
                continue
            card, _visible = self._card(product)
            cards.append(card)
        return cards

    def get_sku(self, sku_id: str):
        """Mirrors B2B GET /api/v1/public/skus/{id}: visible storefront SKU or None."""
        self._fail_if_unavailable()
        if sku_id in self.remote_skus:
            sku = self.remote_skus[sku_id]
            card = self.remote_products.get(sku["product_id"])
            if card and card["status"] == "MODERATED" and int(sku.get("active_quantity") or 0) > 0:
                return sku
            return None
        self.db.expire_all()
        sku = self.db.get(SKU, sku_id)
        if sku is None or sku.deleted or sku_id in self.removed_skus:
            return None
        product = self.db.get(Product, sku.product_id)
        if product is None:
            return None
        card, visible = self._card(product)
        if not visible:
            return None
        live = next((s for s in card["skus"] if s["id"] == sku_id), None)
        return live

    def _subtree(self, category_id):
        ids, frontier = {category_id}, [category_id]
        while frontier:
            children = [c.id for c in self.db.query(Category).filter(Category.parent_id.in_(frontier))]
            frontier = [c for c in children if c not in ids]
            ids.update(frontier)
        return ids

    def category_exists(self, category_id: str) -> bool:
        self._fail_if_unavailable()
        if category_id in self.remote_categories:
            return True
        self.db.expire_all()
        return self.db.get(Category, category_id) is not None

    def list_products(self, params):
        """Mirrors B2B GET /public/products: visibility, category subtree, search, price over available SKUs,
        seller, characteristic filters, sort, then pagination with total_count before slicing."""
        self.list_calls.append(list(params))
        self._fail_if_unavailable()
        q: dict[str, list[str]] = {}
        for key, value in params:
            q.setdefault(key, []).append(value)
        one = lambda k, d=None: q[k][0] if k in q else d  # noqa: E731
        if one("category_id") and not self.category_exists(one("category_id")):
            from fastapi import HTTPException

            raise HTTPException(
                status_code=404,
                detail={"code": "NOT_FOUND", "message": f"Category with id {one('category_id')} not found"},
            )
        self.db.expire_all()
        # Preserve Unicode letters (Cyrillic names); [^a-z0-9] used to collapse them to "" and mix attributes.
        aliases = {
            "brand": "brand",
            "бренд": "brand",
            "memory": "memory",
            "память": "memory",
            "объём_памяти": "memory",
            "объем_памяти": "memory",
            "color": "color",
            "цвет": "color",
            "original": "original",
            "оригинальный_товар": "original",
        }

        def norm_key(v: str) -> str:
            key = re.sub(r"[^\w]+", "_", v.strip().casefold(), flags=re.UNICODE).strip("_")
            return aliases.get(key, key)

        matched = []
        cat_id = one("category_id")
        subtree = self._subtree(cat_id) if cat_id else set()

        def _pairs(card):
            pairs = {(norm_key(c["name"]), c["value"].strip().casefold()) for c in card["characteristics"]}
            for sku in card["skus"]:
                pairs |= {(norm_key(c["name"]), c["value"].strip().casefold()) for c in sku["characteristics"]}
            return pairs

        wanted = {
            norm_key(k[len("filters[") : -1]): {v.strip().casefold() for v in vs}
            for k, vs in q.items()
            if k.startswith("filters[")
        }

        for product in self.db.query(Product).all():
            card, visible = self._card(product)
            if not visible:
                continue
            if cat_id and product.category_id not in subtree:
                continue
            if one("seller_id") and product.seller_id != one("seller_id"):
                continue
            if one("search"):
                needle = one("search").lower()
                if needle not in product.title.lower() and needle not in product.description.lower():
                    continue
            def _current(s):
                return max(int(s["price"]) - max(int(s.get("discount") or 0), 0), 0)

            price = min(_current(s) for s in card["skus"] if s["active_quantity"] > 0)
            if one("min_price") is not None and price < int(one("min_price")):
                continue
            if one("max_price") is not None and price > int(one("max_price")):
                continue
            if wanted and not all(any((k, v) in _pairs(card) for v in vals) for k, vals in wanted.items()):
                continue
            reserved = sum(s.reserved_quantity for s in product.skus)
            matched.append(
                {
                    "id": product.id,
                    "title": product.title,
                    "slug": product.slug,
                    "status": "MODERATED",
                    "category_id": product.category_id,
                    "min_price": price,
                    "cover_image": None,
                    "created_at": product.created_at.isoformat(),
                    "_sort_price": price,
                    "_sort_reserved": reserved,
                    "_sort_created": product.created_at.isoformat(),
                }
            )

        # Products that exist only in B2B (no local Category / Product rows).
        for card in self.remote_products.values():
            if card.get("status") != "MODERATED":
                continue
            if not any(int(s.get("active_quantity") or 0) > 0 for s in card.get("skus", [])):
                continue
            if cat_id and card["category_id"] not in subtree and card["category_id"] != cat_id:
                continue
            if one("seller_id") and card.get("seller_id") != one("seller_id"):
                continue
            if one("search"):
                needle = one("search").lower()
                if needle not in card.get("title", "").lower() and needle not in card.get("description", "").lower():
                    continue
            in_stock = [s for s in card["skus"] if int(s.get("active_quantity") or 0) > 0]

            def _remote_current(s):
                return max(int(s["price"]) - max(int(s.get("discount") or 0), 0), 0)

            price = min(_remote_current(s) for s in in_stock)
            if one("min_price") is not None and price < int(one("min_price")):
                continue
            if one("max_price") is not None and price > int(one("max_price")):
                continue
            if wanted and not all(any((k, v) in _pairs(card) for v in vals) for k, vals in wanted.items()):
                continue
            matched.append(
                {
                    "id": card["id"],
                    "title": card["title"],
                    "slug": card.get("slug", ""),
                    "status": "MODERATED",
                    "category_id": card["category_id"],
                    "min_price": price,
                    "cover_image": None,
                    "created_at": card.get("created_at", "2024-01-01T00:00:00+00:00"),
                    "_sort_price": price,
                    "_sort_reserved": 0,
                    "_sort_created": card.get("created_at", "2024-01-01T00:00:00+00:00"),
                }
            )

        matched.sort(key=lambda m: (m["_sort_created"], m["id"]), reverse=True)
        sort = one("sort", "created_desc")
        if sort == "price_asc":
            matched.sort(key=lambda m: m["_sort_price"])
        elif sort == "price_desc":
            matched.sort(key=lambda m: m["_sort_price"], reverse=True)
        elif sort == "popular":
            matched.sort(key=lambda m: m["_sort_reserved"], reverse=True)
        limit, offset = int(one("limit", 20)), int(one("offset", 0))
        page = matched[offset : offset + limit]
        return {
            "items": [
                {k: v for k, v in row.items() if not k.startswith("_")}
                for row in page
            ],
            "total_count": len(matched),
            "limit": limit,
            "offset": offset,
        }


@pytest.fixture()
def b2b_catalog(db_session):
    return FakeB2BCatalog(db_session)


@pytest.fixture()
def b2b_client(b2b_catalog):
    client = B2BClient(catalog_api=b2b_catalog)
    set_b2b_client(client)
    yield client
    set_b2b_client(B2BClient())


@pytest.fixture()
def client(db_session, b2b_client, monkeypatch):
    from app.cancel_worker import stop_cancel_worker
    from app.config import settings

    monkeypatch.setattr(settings, "cancel_worker_enabled", False)
    stop_cancel_worker()

    def _override():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    stop_cancel_worker()


@pytest.fixture()
def buyer_id(db_session) -> str:
    buyer = Buyer(id=str(uuid.uuid4()), email=f"buyer-{uuid.uuid4().hex[:8]}@example.com", first_name="Test")
    db_session.add(buyer)
    db_session.commit()
    return buyer.id


@pytest.fixture()
def auth_headers(buyer_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(buyer_id)}"}


@pytest.fixture()
def session_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture()
def category(db_session) -> Category:
    cat = Category(id=str(uuid.uuid4()), name="Smartphones", slug="smartphones")
    db_session.add(cat)
    db_session.commit()
    return cat


def _make_product(
    db_session,
    *,
    category_id: str,
    title: str,
    description: str = "",
    status: str = "MODERATED",
    deleted: bool = False,
    stock: int = 10,
    price: int = 10000,
    sku_name: str = "Default",
) -> tuple[Product, SKU]:
    product = Product(
        id=str(uuid.uuid4()),
        category_id=category_id,
        title=title,
        slug=title.lower().replace(" ", "-"),
        description=description or f"Description for {title}",
        status=status,
        deleted=deleted,
        rating=4.5,
        popularity=10,
    )
    product.images.append(
        ProductImage(url=f"https://cdn.example/{product.slug}.jpg", ordering=0, is_main=True)
    )
    sku = SKU(
        id=str(uuid.uuid4()),
        name=sku_name,
        price=price,
        active_quantity=stock,
        sku_code=str(uuid.uuid4()),
    )
    sku.images.append(SKUImage(url=f"https://cdn.example/{product.slug}-sku.jpg", ordering=0, is_main=True))
    product.skus.append(sku)
    db_session.add(product)
    db_session.commit()
    db_session.refresh(product)
    db_session.refresh(sku)
    return product, sku


@pytest.fixture()
def seeded_catalog(db_session, category):
    filt = CategoryFilter(
        id=str(uuid.uuid4()),
        category_id=category.id,
        name="Brand",
        slug="brand",
        filter_type="list",
    )
    val_a = FilterValue(id=str(uuid.uuid4()), value="Apple")
    val_b = FilterValue(id=str(uuid.uuid4()), value="Samsung")
    filt.values.extend([val_a, val_b])
    db_session.add(filt)

    p1, s1 = _make_product(
        db_session,
        category_id=category.id,
        title="Product 1",
        description="Description 1 common",
        price=15000,
        stock=5,
        sku_name="128GB",
    )
    p2, s2 = _make_product(
        db_session,
        category_id=category.id,
        title="Product 2",
        description="Description 1 common",
        price=20000,
        stock=8,
        sku_name="256GB",
    )
    db_session.add(ProductFilterValue(product_id=p1.id, filter_id=filt.id, value="Apple"))
    db_session.add(ProductFilterValue(product_id=p2.id, filter_id=filt.id, value="Samsung"))
    db_session.add(ProductCharacteristic(product_id=p1.id, name="Brand", value="Apple"))
    db_session.add(ProductCharacteristic(product_id=p2.id, name="Brand", value="Samsung"))
    db_session.commit()
    return {
        "category": category,
        "filters": (filt,),
        "values": (val_a, val_b),
        "products": (p1, p2),
        "skus": (s1, s2),
    }


@pytest.fixture()
def visibility_catalog(db_session, category):
    visible, _ = _make_product(db_session, category_id=category.id, title="Visible", stock=3)
    hidden_status, _ = _make_product(
        db_session, category_id=category.id, title="Blocked", status="BLOCKED", stock=3
    )
    hidden_stock, _ = _make_product(
        db_session, category_id=category.id, title="NoStock", stock=0
    )
    return {
        "category": category,
        "visible_product": visible,
        "hidden_by_status_product": hidden_status,
        "hidden_by_stock_product": hidden_stock,
    }


@pytest.fixture()
def product_card_data(db_session, category):
    product, sku1 = _make_product(
        db_session, category_id=category.id, title="iPhone 15", stock=5, sku_name="256GB Black"
    )
    sku2 = SKU(
        id=str(uuid.uuid4()),
        product_id=product.id,
        name="256GB White",
        price=12999000,
        active_quantity=2,
    )
    sku2.images.append(SKUImage(url="https://cdn.example/iphone-15-white.jpg", ordering=0, is_main=True))
    db_session.add(sku2)
    db_session.commit()
    return {"base_product": product, "skus": (sku1, sku2)}


@pytest.fixture()
def blocked_product_data(db_session, category):
    product, sku = _make_product(
        db_session, category_id=category.id, title="Blocked Phone", status="BLOCKED", stock=5
    )
    return {"base_product": product, "skus": (sku,)}


@pytest.fixture()
def out_of_stock_sku_product(db_session, category):
    product, sku = _make_product(
        db_session, category_id=category.id, title="Mixed Stock", stock=0, sku_name="OOS"
    )
    in_stock = SKU(
        id=str(uuid.uuid4()),
        product_id=product.id,
        name="InStock",
        price=1000,
        active_quantity=4,
    )
    db_session.add(in_stock)
    db_session.commit()
    return {"base_product": product, "skus": (sku, in_stock)}


@pytest.fixture()
def address(db_session, buyer_id) -> Address:
    addr = Address(
        id=str(uuid.uuid4()),
        buyer_id=buyer_id,
        country="RU",
        city="Ekaterinburg",
        street="Mira",
        building="19",
        apartment="42",
    )
    db_session.add(addr)
    db_session.commit()
    return addr


@pytest.fixture()
def payment_method(db_session, buyer_id) -> PaymentMethod:
    method = PaymentMethod(
        id=str(uuid.uuid4()),
        buyer_id=buyer_id,
        type="CARD",
        card_last4="4242",
        card_brand="VISA",
        is_default=True,
    )
    db_session.add(method)
    db_session.commit()
    return method


@pytest.fixture()
def cart_with_item(db_session, buyer_id, seeded_catalog):
    sku = seeded_catalog["skus"][0]
    item = CartItem(
        id=str(uuid.uuid4()),
        user_id=buyer_id,
        sku_id=sku.id,
        quantity=2,
        unit_price_at_add=sku.price,
    )
    db_session.add(item)
    db_session.commit()
    return {"item": item, "sku": sku, "product": seeded_catalog["products"][0]}


@pytest.fixture()
def guest_cart_item(db_session, session_id, seeded_catalog):
    sku = seeded_catalog["skus"][0]
    item = CartItem(
        id=str(uuid.uuid4()),
        session_id=session_id,
        sku_id=sku.id,
        quantity=1,
        unit_price_at_add=sku.price,
    )
    db_session.add(item)
    db_session.commit()
    return {"item": item, "sku": sku, "product": seeded_catalog["products"][0], "session_id": session_id}
