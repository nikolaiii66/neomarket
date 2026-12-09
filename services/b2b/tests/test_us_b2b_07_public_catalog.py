from uuid import UUID, uuid4

from app.auth import create_access_token
from app.models import Category
from tests.helpers import create_product, create_sku, moderate_product

CATALOG = "/api/v1/public/products"
BATCH = "/api/v1/public/products/batch"
CART_BATCH = "/api/v1/public/products/cart-batch"


def _publish(
    client,
    seller_headers,
    moderation_headers,
    category_id,
    *,
    title="Phone",
    description="Desc",
    price=1000,
    discount=10,
    stock=3,
    characteristics=None,
    sku_characteristics=None,
    moderate=True,
):
    product = client.post(
        "/api/v1/products",
        headers=seller_headers,
        json={
            "title": title,
            "description": description,
            "category_id": category_id,
            "images": [{"url": f"/s3/{title}.jpg", "ordering": 0}],
            "characteristics": characteristics or [],
        },
    ).json()
    sku = client.post(
        "/api/v1/skus",
        headers=seller_headers,
        json={
            "product_id": product["id"],
            "name": f"{title}-sku",
            "price": price,
            "discount": discount,
            "article": f"ART-{title}",
            "cost_price": 1,
            "stock_quantity": stock,
            "images": [{"url": "/s3/sku.jpg", "ordering": 0}],
            "characteristics": sku_characteristics or [],
        },
    ).json()
    if moderate:
        moderate_product(client, moderation_headers, product["id"], "MODERATED")
    return product, sku


def _ids(response):
    assert response.status_code == 200
    return [item["id"] for item in response.json()["items"]]


def test_catalog_returns_moderated_in_stock_products(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"], stock=3)
    moderate_product(client, moderation_headers, product["id"], "MODERATED")

    # CREATED without moderation must stay hidden
    hidden = create_product(client, auth_headers, category_id, title="Hidden")
    create_sku(client, auth_headers, hidden["id"], stock=3)

    response = client.get(CATALOG, headers=b2c_headers)
    assert response.status_code == 200
    page = response.json()
    assert isinstance(page, dict)
    assert set(page) == {"items", "total_count", "limit", "offset"}
    assert page["total_count"] == 1
    assert page["limit"] == 20 and page["offset"] == 0

    item = page["items"][0]
    assert item["id"] == product["id"]
    assert item["status"] == "MODERATED"
    assert item["created_at"]
    for field in ("id", "title", "slug", "status", "category_id", "min_price", "created_at"):
        assert field in item
    assert item["category_id"] == category_id
    assert item["min_price"] == 1000
    assert item["cover_image"] == "/s3/p.jpg"
    assert hidden["id"] not in _ids(response)


def test_catalog_excludes_hard_blocked(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    product = create_product(client, auth_headers, category_id)
    create_sku(client, auth_headers, product["id"], stock=3)
    moderate_product(client, moderation_headers, product["id"], "BLOCKED", hard_block=True)
    response = client.get(CATALOG, headers=b2c_headers)
    assert response.status_code == 200
    assert product["id"] not in _ids(response)
    assert response.json()["total_count"] == 0


def test_catalog_missing_service_key_returns_401(client):
    assert client.get(CATALOG).status_code == 401
    assert client.post(BATCH, json={"product_ids": []}).status_code == 401


def test_catalog_response_has_no_cost_price(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    product, _ = _publish(client, auth_headers, moderation_headers, category_id)
    response = client.get(f"{CATALOG}/{product['id']}", headers=b2c_headers)
    assert response.status_code == 200
    data = response.json()
    assert "cost_price" not in data
    assert "reserved_quantity" not in data
    assert data["skus"], "expected at least one sku"
    for sku in data["skus"]:
        assert "cost_price" not in sku
        assert "reserved_quantity" not in sku
        assert sku["name"]


def test_catalog_excludes_deleted_and_zero_stock_products(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    visible, _ = _publish(client, auth_headers, moderation_headers, category_id, title="Visible")
    deleted, _ = _publish(client, auth_headers, moderation_headers, category_id, title="Deleted")
    empty, _ = _publish(client, auth_headers, moderation_headers, category_id, title="Empty", stock=0)
    assert client.delete(f"/api/v1/products/{deleted['id']}", headers=auth_headers).status_code == 204

    response = client.get(CATALOG, headers=b2c_headers)
    assert _ids(response) == [visible["id"]]
    assert response.json()["total_count"] == 1

    batch = client.post(
        BATCH,
        headers=b2c_headers,
        json={"product_ids": [visible["id"], deleted["id"], empty["id"]]},
    )
    # Catalog batch is publishable-only (same as GET catalog): OOS and deleted omitted.
    assert [p["id"] for p in batch.json()] == [visible["id"]]

    cart_batch = client.post(
        CART_BATCH,
        headers=b2c_headers,
        json={"product_ids": [visible["id"], deleted["id"], empty["id"]]},
    )
    # Cart enrichment keeps zero-stock so B2C can label OUT_OF_STOCK; deleted is omitted.
    assert [p["id"] for p in cart_batch.json()] == [visible["id"], empty["id"]]
    assert next(p for p in cart_batch.json() if p["id"] == empty["id"])["skus"][0]["active_quantity"] == 0


def test_public_product_direct_link_allows_zero_stock(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """List hides fully OOS products; GET by id still returns the moderated card for deep links."""
    empty, _ = _publish(client, auth_headers, moderation_headers, category_id, title="SoldOut", stock=0)
    assert empty["id"] not in _ids(client.get(CATALOG, headers=b2c_headers))
    response = client.get(f"{CATALOG}/{empty['id']}", headers=b2c_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == empty["id"]
    assert body["status"] == "MODERATED"
    assert body["skus"] and all(s["active_quantity"] == 0 for s in body["skus"])


def test_catalog_pagination_reports_total_count(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    created = [
        _publish(client, auth_headers, moderation_headers, category_id, title=f"P{i}")[0]["id"]
        for i in range(3)
    ]
    response = client.get(CATALOG, headers=b2c_headers, params={"limit": 1, "offset": 1})
    page = response.json()
    assert page["total_count"] == 3 and page["limit"] == 1 and page["offset"] == 1
    assert [i["id"] for i in page["items"]] == [created[1]]  # default created_desc: P2, P1, P0
    assert client.get(CATALOG, headers=b2c_headers, params={"limit": 0}).status_code == 422
    assert client.get(CATALOG, headers=b2c_headers, params={"limit": 101}).status_code == 422
    assert client.get(CATALOG, headers=b2c_headers, params={"offset": -1}).status_code == 422


def test_catalog_sort_changes_first_page_and_defaults_to_created_desc(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    mid = _publish(client, auth_headers, moderation_headers, category_id, title="Mid", price=200)[0]["id"]
    cheap = _publish(client, auth_headers, moderation_headers, category_id, title="Cheap", price=100)[0]["id"]
    pricey = _publish(client, auth_headers, moderation_headers, category_id, title="Pricey", price=300)[0]["id"]

    def first(**params):
        return _ids(client.get(CATALOG, headers=b2c_headers, params={"limit": 1, **params}))[0]

    assert _ids(client.get(CATALOG, headers=b2c_headers)) == [pricey, cheap, mid]
    assert first() == pricey
    assert first(sort="created_desc") == pricey
    assert first(sort="price_asc") == cheap
    assert first(sort="price_desc") == pricey
    assert _ids(client.get(CATALOG, headers=b2c_headers, params={"sort": "price_asc"})) == [cheap, mid, pricey]
    assert _ids(client.get(CATALOG, headers=b2c_headers, params={"sort": "price_desc"})) == [pricey, mid, cheap]
    assert client.get(CATALOG, headers=b2c_headers, params={"sort": "bogus"}).status_code == 422
    assert client.get(CATALOG, headers=b2c_headers, params={"sort": "popular"}).status_code == 200


def test_catalog_filters_by_category_search_price_and_seller(
    client, auth_headers, category_id, moderation_headers, b2c_headers, db_session
):
    child = Category(id=str(uuid4()), name="Smartphones", parent_id=category_id)
    other = Category(id=str(uuid4()), name="Laptops")
    db_session.add_all([child, other])
    db_session.commit()
    second_seller_id = str(uuid4())
    second_seller = {"Authorization": f"Bearer {create_access_token(second_seller_id)}"}

    a = _publish(client, auth_headers, moderation_headers, category_id, title="Galaxy phone", price=500)[0]["id"]
    b = _publish(client, auth_headers, moderation_headers, child.id, title="iPhone", price=900)[0]["id"]
    c = _publish(client, second_seller, moderation_headers, other.id, title="ThinkPad", price=1500)[0]["id"]

    def ids(**params):
        return set(_ids(client.get(CATALOG, headers=b2c_headers, params=params)))

    assert ids() == {a, b, c}
    assert ids(category_id=category_id) == {a, b}  # includes subcategory
    assert ids(category_id=child.id) == {b}
    assert ids(category_id=other.id) == {c}
    assert ids(search="PHONE") == {a, b}
    assert ids(search="thinkpad") == {c}
    assert client.get(CATALOG, headers=b2c_headers, params={"search": "ab"}).status_code == 422
    assert ids(min_price=600) == {b, c}
    assert ids(max_price=900) == {a, b}
    assert ids(min_price=600, max_price=1000) == {b}
    assert ids(seller_id=second_seller_id) == {c}
    assert ids(seller_id=str(uuid4())) == set()

    # filters are applied before pagination: total_count counts matches, page is a slice of matches
    page = client.get(CATALOG, headers=b2c_headers, params={"min_price": 600, "limit": 1}).json()
    assert page["total_count"] == 2 and len(page["items"]) == 1


def test_catalog_filters_by_characteristics(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    apple_256 = _publish(
        client, auth_headers, moderation_headers, category_id, title="A",
        characteristics=[{"name": "Brand", "value": "Apple"}],
        sku_characteristics=[{"name": "Memory", "value": "256"}],
    )[0]["id"]
    apple_128 = _publish(
        client, auth_headers, moderation_headers, category_id, title="B",
        characteristics=[{"name": "Brand", "value": "Apple"}],
        sku_characteristics=[{"name": "Memory", "value": "128"}],
    )[0]["id"]
    samsung_256 = _publish(
        client, auth_headers, moderation_headers, category_id, title="C",
        characteristics=[{"name": "Brand", "value": "Samsung"}],
        sku_characteristics=[{"name": "Memory", "value": "256"}],
    )[0]["id"]

    def ids(query):
        return set(_ids(client.get(f"{CATALOG}?{query}", headers=b2c_headers)))

    assert ids("filters[brand]=apple") == {apple_256, apple_128}
    assert ids("filters[brand]=apple&filters[brand]=samsung") == {apple_256, apple_128, samsung_256}
    assert ids("filters[brand]=apple&filters[memory]=256") == {apple_256}
    assert ids("filters[memory]=256") == {apple_256, samsung_256}
    assert ids("filters[brand]=nokia") == set()

    page = client.get(f"{CATALOG}?filters[memory]=256&limit=1", headers=b2c_headers).json()
    assert page["total_count"] == 2 and len(page["items"]) == 1



def test_catalog_brand_filter_matches_cyrillic_characteristic_name(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Canon example: characteristic name is "Бренд"; OpenAPI filter key is filters[brand]."""
    product_id = _publish(
        client,
        auth_headers,
        moderation_headers,
        category_id,
        title="CanonBrandPhone",
        characteristics=[{"name": "Бренд", "value": "Apple"}],
        sku_characteristics=[{"name": "Память", "value": "256"}],
    )[0]["id"]
    other_id = _publish(
        client,
        auth_headers,
        moderation_headers,
        category_id,
        title="OtherBrandPhone",
        characteristics=[{"name": "Бренд", "value": "Samsung"}],
    )[0]["id"]

    def ids(query: str) -> set[str]:
        return set(_ids(client.get(f"{CATALOG}?{query}", headers=b2c_headers)))

    assert product_id in ids("filters[brand]=apple")
    assert ids("filters[brand]=apple") == {product_id}
    assert ids("filters[brand]=samsung") == {other_id}
    assert ids("filters[memory]=256") == {product_id}
    # Cyrillic filter key also works against the same characteristic
    assert ids("filters[Бренд]=apple") == {product_id}



def test_batch_ids_returns_visible_subset(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    first, first_sku = _publish(
        client, auth_headers, moderation_headers, category_id, title="First",
        characteristics=[{"name": "Brand", "value": "Apple"}],
        sku_characteristics=[{"name": "Color", "value": "Black"}],
    )
    second, _ = _publish(client, auth_headers, moderation_headers, category_id, title="Second")
    hidden, _ = _publish(client, auth_headers, moderation_headers, category_id, title="NotYet", moderate=False)
    missing = str(uuid4())

    response = client.post(
        BATCH,
        headers=b2c_headers,
        json={"product_ids": [second["id"], hidden["id"], missing, first["id"], second["id"]]},
    )
    assert response.status_code == 200
    cards = response.json()
    # Catalog batch: publishable subset in request order; ON_MODERATION / unknown omitted.
    assert [c["id"] for c in cards] == [second["id"], first["id"]]

    card = next(c for c in cards if c["id"] == first["id"])
    for field in (
        "id", "seller_id", "category_id", "title", "slug", "description", "status", "images",
        "characteristics", "skus", "created_at", "updated_at",
    ):
        assert field in card
    assert card["status"] == "MODERATED"
    assert card["seller_id"] == first["seller_id"]
    assert "cost_price" not in card and "reserved_quantity" not in card

    UUID(card["characteristics"][0]["id"])
    assert card["characteristics"][0]["name"] == "Brand"

    sku = card["skus"][0]
    assert sku["id"] == first_sku["id"]
    assert sku["name"] == "First-sku"
    assert "title" not in sku
    assert sku["discount"] == 10
    assert sku["active_quantity"] == 3
    assert sku["article"] == "ART-First"
    assert "cost_price" not in sku and "reserved_quantity" not in sku
    assert sku["characteristics"][0]["id"] == first_sku["characteristics"][0]["id"]
    UUID(sku["characteristics"][0]["id"])

    cart = client.post(
        CART_BATCH,
        headers=b2c_headers,
        json={"product_ids": [second["id"], hidden["id"], missing, first["id"], second["id"]]},
    )
    assert cart.status_code == 200
    cart_cards = cart.json()
    assert [c["id"] for c in cart_cards] == [second["id"], hidden["id"], first["id"]]
    assert next(c for c in cart_cards if c["id"] == hidden["id"])["status"] == "ON_MODERATION"


def test_batch_validates_product_ids(client, b2c_headers):
    assert client.post(BATCH, headers=b2c_headers, json={}).status_code == 422
    assert client.post(BATCH, headers=b2c_headers, json={"product_ids": []}).json() == []
    too_many = [str(uuid4()) for _ in range(101)]
    assert client.post(BATCH, headers=b2c_headers, json={"product_ids": too_many}).status_code == 422
    assert client.post(BATCH, headers=b2c_headers, json={"product_ids": ["not-a-uuid"]}).status_code == 422


def test_public_sku_returns_storefront_variant(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    product, sku = _publish(client, auth_headers, moderation_headers, category_id, title="SkuCard")
    ok = client.get(f"/api/v1/public/skus/{sku['id']}", headers=b2c_headers)
    assert ok.status_code == 200
    body = ok.json()
    assert body["id"] == sku["id"]
    assert body["product_id"] == product["id"]
    assert body["active_quantity"] == 3
    assert "cost_price" not in body

    empty, empty_sku = _publish(
        client, auth_headers, moderation_headers, category_id, title="EmptySku", stock=0
    )
    assert client.get(f"/api/v1/public/skus/{empty_sku['id']}", headers=b2c_headers).status_code == 404
    assert client.get(f"/api/v1/public/skus/{uuid4()}", headers=b2c_headers).status_code == 404


def test_catalog_unknown_category_returns_404(client, b2c_headers, category_id):
    missing = str(uuid4())
    response = client.get(CATALOG, headers=b2c_headers, params={"category_id": missing})
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"

    empty_ok = client.get(CATALOG, headers=b2c_headers, params={"category_id": category_id})
    assert empty_ok.status_code == 200
    assert empty_ok.json()["items"] == []
    assert empty_ok.json()["total_count"] == 0


def test_catalog_cyrillic_filter_names_stay_distinct(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """Two Cyrillic attribute names with the same value must not mix when filtering."""
    first, _ = _publish(
        client, auth_headers, moderation_headers, category_id, title="ByBrand",
        characteristics=[{"name": "Бренд", "value": "Apple"}],
    )
    second, _ = _publish(
        client, auth_headers, moderation_headers, category_id, title="ByShade",
        characteristics=[{"name": "Оттенок", "value": "Apple"}],
    )

    def ids(query: str) -> set[str]:
        return set(_ids(client.get(f"{CATALOG}?{query}", headers=b2c_headers)))

    assert ids("filters[Бренд]=Apple") == {first["id"]}
    assert ids("filters[Оттенок]=Apple") == {second["id"]}
    assert ids("filters[Бренд]=Apple&filters[Оттенок]=Apple") == set()


def test_catalog_filters_and_sorts_by_current_price_after_discount(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """List/filter/sort use max(price−discount,0), not list price (arbiter + b2b-flows.md:196)."""
    discounted = _publish(
        client, auth_headers, moderation_headers, category_id,
        title="SalePhone", price=10000, discount=4000,
    )[0]["id"]
    full = _publish(
        client, auth_headers, moderation_headers, category_id,
        title="FullPhone", price=8000, discount=0,
    )[0]["id"]

    page = client.get(CATALOG, headers=b2c_headers, params={"max_price": 7000})
    assert page.status_code == 200
    ids = set(_ids(page))
    assert discounted in ids
    assert full not in ids

    shorts = {i["id"]: i["min_price"] for i in page.json()["items"]}
    assert shorts[discounted] == 6000

    ordered = _ids(client.get(CATALOG, headers=b2c_headers, params={"sort": "price_asc"}))
    assert ordered.index(discounted) < ordered.index(full)


def test_catalog_memory_filter_matches_full_canon_name(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """filters[memory]=256 must match characteristic name «Объём памяти» (and «Объем памяти»)."""
    from app.services import _norm_key

    for name in ("Объём памяти", "Объем памяти", "память", "memory"):
        assert _norm_key(name) == "memory"
    assert _norm_key("оригинальный товар") == "original"

    product_id = _publish(
        client,
        auth_headers,
        moderation_headers,
        category_id,
        title="MemoryCanonPhone",
        characteristics=[{"name": "Бренд", "value": "Apple"}],
        sku_characteristics=[{"name": "Объём памяти", "value": "256"}],
    )[0]["id"]
    other = _publish(
        client,
        auth_headers,
        moderation_headers,
        category_id,
        title="MemoryOtherPhone",
        sku_characteristics=[{"name": "Объём памяти", "value": "128"}],
    )[0]["id"]

    def ids(query: str) -> set[str]:
        return set(_ids(client.get(f"{CATALOG}?{query}", headers=b2c_headers)))

    assert ids("filters[memory]=256") == {product_id}
    assert product_id not in ids("filters[memory]=128")
    assert other in ids("filters[memory]=128")
    # Value chain: filter value equals stored value (no strip of units if present).
    gb = _publish(
        client,
        auth_headers,
        moderation_headers,
        category_id,
        title="MemoryGbPhone",
        sku_characteristics=[{"name": "Объём памяти", "value": "256 ГБ"}],
    )[0]["id"]
    assert ids("filters[memory]=256%20ГБ") == {gb}
    assert gb not in ids("filters[memory]=256")


def test_characteristic_alias_pairs_match_b2c():
    """Canon alias pairs must normalize to the same key in B2B (parity with B2C)."""
    from app.services import _norm_key

    pairs = [
        ("brand", "Бренд"),
        ("memory", "Объём памяти"),
        ("memory", "Объем памяти"),
        ("memory", "Память"),
        ("color", "Цвет"),
        ("original", "Оригинальный товар"),
    ]
    for english, cyrillic in pairs:
        assert _norm_key(english) == _norm_key(cyrillic) == (
            "brand" if english == "brand" else "memory" if english == "memory" else "color" if english == "color" else "original"
        )


def test_catalog_get_ids_returns_visible_subset(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """GET /public/products?ids=… returns only the publishable subset (same visibility as list)."""
    first, _ = _publish(client, auth_headers, moderation_headers, category_id, title="IdsFirst")
    second, _ = _publish(client, auth_headers, moderation_headers, category_id, title="IdsSecond")
    hidden, _ = _publish(
        client, auth_headers, moderation_headers, category_id, title="IdsHidden", moderate=False
    )
    missing = str(uuid4())
    response = client.get(
        CATALOG,
        headers=b2c_headers,
        params={"ids": ",".join([second["id"], hidden["id"], missing, first["id"], second["id"]])},
    )
    assert response.status_code == 200
    body = response.json()
    assert set(_ids(response)) == {second["id"], first["id"]}
    assert hidden["id"] not in _ids(response)
    assert missing not in _ids(response)
    assert body["total_count"] == 2


def test_catalog_seller_jwt_without_service_key_returns_401(
    client, auth_headers, category_id, moderation_headers
):
    """Seller JWT alone must not access the public catalog — service key required."""
    product, _ = _publish(client, auth_headers, moderation_headers, category_id, title="SellerOnly")
    assert client.get(CATALOG, headers=auth_headers).status_code == 401
    assert client.post(BATCH, headers=auth_headers, json={"product_ids": [product["id"]]}).status_code == 401
    assert client.post(CART_BATCH, headers=auth_headers, json={"product_ids": [product["id"]]}).status_code == 401
    assert client.get(f"{CATALOG}/{product['id']}", headers=auth_headers).status_code == 401


_RFC3339_WITH_OFFSET = __import__("re").compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$"
)


def _datetime_fields(node, path="$"):
    """Every string value under a *_at key (any depth)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key.endswith("_at") and isinstance(value, str):
                yield f"{path}.{key}", value
            else:
                yield from _datetime_fields(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _datetime_fields(value, f"{path}[{i}]")


def test_catalog_list_and_batches_return_rfc3339_datetimes_with_offset(
    client, auth_headers, category_id, moderation_headers, b2c_headers
):
    """OpenAPI ``format: date-time`` = RFC 3339: every created_at/updated_at carries Z or ±hh:mm."""
    product, _ = _publish(client, auth_headers, moderation_headers, category_id, title="Dated")
    responses = {
        "list": client.get(CATALOG, headers=b2c_headers),
        "batch": client.post(BATCH, headers=b2c_headers, json={"product_ids": [product["id"]]}),
        "cart-batch": client.post(CART_BATCH, headers=b2c_headers, json={"product_ids": [product["id"]]}),
        "card": client.get(f"{CATALOG}/{product['id']}", headers=b2c_headers),
    }
    for name, response in responses.items():
        assert response.status_code == 200, (name, response.text)
        fields = list(_datetime_fields(response.json()))
        assert fields, name
        bad = [(path, value) for path, value in fields if not _RFC3339_WITH_OFFSET.match(value)]
        assert bad == [], (name, bad)
