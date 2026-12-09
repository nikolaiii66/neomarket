"""US-CAT-03: buyer product card — full SKUs, no seller-internal field leaks."""

import uuid

import httpx
import pytest

from app.b2b_client import B2BClient, HttpB2BCatalogApi, set_b2b_client
from app.config import settings
from app.serializers import FORBIDDEN_BUYER_SKU_FIELDS


def assert_image_ref(image):
    """ImageRef (b2c/openapi.yaml): required id (uuid), url, ordering >= 0."""
    assert {"id", "url", "ordering"} <= set(image)
    assert str(uuid.UUID(image["id"])) == image["id"]
    assert isinstance(image["url"], str) and image["url"].startswith("https://")
    assert isinstance(image["ordering"], int) and image["ordering"] >= 0


def test_product_card_returns_full_data_with_skus(client, product_card_data):
    product = product_card_data["base_product"]
    skus = product_card_data["skus"]
    response = client.get(f"/api/v1/products/{product.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == product.id
    assert body["title"] == product.title
    assert body["description"] == product.description
    assert len(product.images) >= 1
    assert body["images"] == [
        {"id": image.id, "url": image.url, "alt": "", "ordering": image.ordering, "is_main": image.ordering == 0}
        for image in product.images
    ]
    for image in body["images"]:
        assert_image_ref(image)
    assert [item["name"] for item in body["skus"]] == [sku.name for sku in skus]
    assert len(body["skus"]) == 2
    for sku_out, sku in zip(body["skus"], skus, strict=False):
        assert sku_out["price"] == sku.price
        assert "available_quantity" in sku_out
        assert "in_stock" in sku_out
        assert sku_out["images"], "SKU photos are returned as ImageRef objects"
        for image in sku_out["images"]:
            assert_image_ref(image)
        assert sku_out["images"][0]["id"] == sku.images[0].id
    assert "discount" in body


def test_cost_price_absent_in_response(client, product_card_data):
    product = product_card_data["base_product"]
    response = client.get(f"/api/v1/products/{product.id}")
    assert response.status_code == 200
    body = response.json()
    assert "cost_price" not in body["skus"][0]
    assert "reserved_quantity" not in body["skus"][0]
    for sku in body["skus"]:
        assert FORBIDDEN_BUYER_SKU_FIELDS.isdisjoint(sku.keys())
    # Also ensure catalog alias path is safe.
    alt = client.get(f"/api/v1/catalog/products/{product.id}")
    assert alt.status_code == 200
    assert "cost_price" not in alt.json()["skus"][0]


def test_blocked_product_returns_404(client, blocked_product_data):
    product = blocked_product_data["base_product"]
    response = client.get(f"/api/v1/products/{product.id}")
    assert response.status_code == 404


def test_sku_without_stock_is_shown_as_unavailable(client, out_of_stock_sku_product):
    product = out_of_stock_sku_product["base_product"]
    response = client.get(f"/api/v1/products/{product.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == product.id
    oos = next(s for s in body["skus"] if s["name"] == "OOS")
    assert oos["in_stock"] is False
    assert oos["available_quantity"] == 0
    # OOS SKU stays in the list (buyer can still see the variant).
    assert any(s["name"] == "InStock" and s["in_stock"] for s in body["skus"])


def test_deleted_product_returns_404(client, product_card_data, db_session):
    product = product_card_data["base_product"]
    product.deleted = True
    db_session.commit()
    response = client.get(f"/api/v1/products/{product.id}")
    assert response.status_code == 404


def test_discount_from_old_price(client, product_card_data, db_session):
    """Local old_price seeds FakeB2B discount; response maps canon list/current prices."""
    sku = product_card_data["skus"][0]
    list_price = sku.price
    sku.old_price = list_price + 2000  # FakeB2B: discount = old − price
    db_session.commit()
    response = client.get(f"/api/v1/products/{product_card_data['base_product'].id}")
    assert response.status_code == 200
    body = response.json()
    matched = next(s for s in body["skus"] if s["id"] == sku.id)
    assert matched["discount"] == 2000
    assert matched["old_price"] == list_price  # strikethrough = B2B list price
    assert matched["price"] == list_price - 2000  # current = price − discount
    assert body["discount"] >= 2000


def test_min_price_ignores_unavailable_cheaper_sku_but_keeps_it_visible(client, out_of_stock_sku_product, db_session):
    product = out_of_stock_sku_product["base_product"]
    sold_out, in_stock = out_of_stock_sku_product["skus"]
    sold_out.price = 100  # cheaper, but out of stock
    in_stock.price = 5000
    db_session.commit()

    body = client.get(f"/api/v1/products/{product.id}").json()
    assert body["min_price"] == 5000
    assert body["price"] == 5000
    by_name = {s["name"]: s for s in body["skus"]}
    assert by_name["OOS"]["price"] == 100
    assert by_name["OOS"]["in_stock"] is False and by_name["OOS"]["available_quantity"] == 0
    assert by_name["InStock"]["in_stock"] is True

    # the list card agrees with the detail card
    listed = client.get("/api/v1/catalog/products", params={"category_id": product.category_id}).json()
    assert listed["items"][0]["min_price"] == 5000


def test_card_reflects_b2b_approve_and_block_transitions(client, product_card_data, b2b_catalog, db_session):
    product = product_card_data["base_product"]
    url = f"/api/v1/products/{product.id}"
    assert product.status == "MODERATED"  # the stale B2C row never changes in this test

    b2b_catalog.statuses[product.id] = "CREATED"
    assert client.get(url).status_code == 404  # created in B2B, not approved yet

    b2b_catalog.statuses[product.id] = "ON_MODERATION"
    assert client.get(url).status_code == 404

    b2b_catalog.statuses[product.id] = "MODERATED"  # approved in B2B
    approved = client.get(url)
    assert approved.status_code == 200
    assert approved.json()["status"] == "MODERATED"

    b2b_catalog.statuses[product.id] = "BLOCKED"  # blocked in B2B
    assert client.get(url).status_code == 404
    assert client.get(f"/api/v1/catalog/products/{product.id}").status_code == 404

    b2b_catalog.statuses[product.id] = "MODERATED"  # unblocked / re-approved
    assert client.get(url).status_code == 200
    db_session.refresh(product)
    assert product.status == "MODERATED"
    assert b2b_catalog.card_calls, "the card is read from B2B on every request"


def test_card_for_product_unknown_to_b2c_tables_comes_from_b2b(client, product_card_data, b2b_catalog):
    product = product_card_data["base_product"]
    first = product_card_data["skus"][0]
    b2b_catalog.prices[first.id] = 777777
    b2b_catalog.stock[first.id] = 1
    body = client.get(f"/api/v1/products/{product.id}").json()
    sku = next(s for s in body["skus"] if s["id"] == first.id)
    assert sku["price"] == 777777 and sku["available_quantity"] == 1
    assert body["min_price"] == min(s["price"] for s in body["skus"] if s["in_stock"])


def test_product_with_no_stock_left_in_b2b_opens_as_oos(client, product_card_data, b2b_catalog):
    """Direct link stays open when the last variant sells out; catalog list still hides it."""
    product = product_card_data["base_product"]
    b2b_catalog.stock.update({s.id: 0 for s in product_card_data["skus"]})
    response = client.get(f"/api/v1/products/{product.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["has_stock"] is False
    assert body["in_stock"] is False
    assert body["skus"] and all(not s["in_stock"] and s["available_quantity"] == 0 for s in body["skus"])
    listed = client.get("/api/v1/catalog/products", params={"category_id": product.category_id}).json()
    assert product.id not in {item["id"] for item in listed["items"]}


def test_card_old_price_follows_min_price_sku_not_max_discount(client, product_card_data, db_session):
    """Card strikethrough follows the cheapest *current* SKU (canon: price − discount)."""
    cheap, pricey = product_card_data["skus"]
    # cheap: list 1000, no discount → current 1000
    cheap.price = 1000
    cheap.old_price = None
    # pricey: list 5000, discount 4000 → current 1000 (tie); FakeB2B discount = old − price
    pricey.price = 5000
    pricey.old_price = 9000
    db_session.commit()

    body = client.get(f"/api/v1/products/{product_card_data['base_product'].id}").json()
    assert body["min_price"] == 1000
    assert body["price"] == 1000
    by_id = {s["id"]: s for s in body["skus"]}
    assert by_id[cheap.id]["price"] == 1000 and by_id[cheap.id]["old_price"] is None
    assert by_id[cheap.id]["discount"] == 0
    # Canon: strikethrough = list price (5000), current = 5000 − 4000
    assert by_id[pricey.id]["price"] == 1000 and by_id[pricey.id]["old_price"] == 5000
    assert by_id[pricey.id]["discount"] == 4000


def test_cheapest_available_sku_after_discount_sets_current_and_strikethrough(
    client, product_card_data, b2b_catalog
):
    """Canon: current = price − discount; A 8000/500→7500 loses to B 10000/4000→6000."""
    product = product_card_data["base_product"]
    sku_a, sku_b = product_card_data["skus"]
    b2b_catalog.prices[sku_a.id] = 8000
    b2b_catalog.prices[sku_b.id] = 10000
    real_card = b2b_catalog.get_product

    def card_with_discounts(product_id):
        card = real_card(product_id)
        assert card is not None
        for sku in card["skus"]:
            if sku["id"] == sku_a.id:
                sku["discount"] = 500  # current 7500
            elif sku["id"] == sku_b.id:
                sku["discount"] = 4000  # current 6000 — wins the card
        return card

    b2b_catalog.get_product = card_with_discounts  # type: ignore[method-assign]
    body = client.get(f"/api/v1/products/{product.id}").json()
    assert body["min_price"] == 6000
    assert body["price"] == 6000
    assert body["old_price"] == 10000
    assert body["discount"] == 4000
    by_id = {s["id"]: s for s in body["skus"]}
    assert by_id[sku_a.id]["price"] == 7500 and by_id[sku_a.id]["old_price"] == 8000
    assert by_id[sku_b.id]["price"] == 6000 and by_id[sku_b.id]["old_price"] == 10000

def test_image_ordering_clamped_to_openapi_minimum(client, product_card_data, db_session):
    from app.models import ProductImage

    product = product_card_data["base_product"]
    sku = product_card_data["skus"][0]
    product.images[0].ordering = -3
    product.images.append(ProductImage(url="https://cdn.example/extra-product.jpg", ordering=-1, is_main=False))
    sku.images[0].ordering = -5
    db_session.commit()

    body = client.get(f"/api/v1/products/{product.id}").json()
    orderings = [img["ordering"] for img in body["images"]]
    assert orderings == list(range(len(orderings)))
    assert all(img["ordering"] >= 0 for img in body["images"])
    assert body["images"][0]["is_main"] is True
    assert sum(1 for img in body["images"] if img.get("is_main")) == 1
    sku_imgs = next(s["images"] for s in body["skus"] if s["id"] == sku.id)
    assert [img["ordering"] for img in sku_imgs] == list(range(len(sku_imgs)))
    assert all(img["ordering"] >= 0 for img in sku_imgs)


def test_unknown_product_is_404(client):
    assert client.get(f"/api/v1/products/{uuid.uuid4()}").status_code == 404


def test_card_b2b_unavailable_is_503_not_404(client, product_card_data, b2b_catalog):
    b2b_catalog.unavailable = True
    response = client.get(f"/api/v1/products/{product_card_data['base_product'].id}")
    assert response.status_code == 503
    assert response.json()["code"] == "B2B_UNAVAILABLE"


@pytest.mark.parametrize(("b2b_status", "expected"), [(404, 404), (500, 503)])
def test_http_adapter_maps_b2b_statuses(client, monkeypatch, b2b_status, expected):
    sent = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        sent.update(url=url, headers=headers)
        return httpx.Response(b2b_status)

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(settings, "b2b_base_url", "http://b2b.test")
    monkeypatch.setattr(settings, "b2b_service_key", "svc-key")
    set_b2b_client(B2BClient())
    product_id = str(uuid.uuid4())
    response = client.get(f"/api/v1/products/{product_id}")
    assert response.status_code == expected
    assert sent["url"] == f"http://b2b.test/api/v1/public/products/{product_id}"
    assert sent["headers"] == {"X-Service-Key": "svc-key"}


def test_http_adapter_returns_card_json(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json={"id": "x"}))
    assert HttpB2BCatalogApi().get_product("x") == {"id": "x"}


def test_invalid_image_urls_are_dropped_and_ordering_renumbered(client, product_card_data, db_session):
    from app.models import ProductImage

    product = product_card_data["base_product"]
    product.images.clear()
    product.images.append(ProductImage(url="not a url", ordering=0, is_main=True))
    product.images.append(ProductImage(url="https://cdn.example/ok.jpg", ordering=1, is_main=False))
    product.images.append(ProductImage(url="ftp://cdn.example/no.jpg", ordering=2, is_main=False))
    # Bare % in hostname is not a valid %HH escape — drop it.
    product.images.append(ProductImage(url="https://cdn%zz.example/bad.jpg", ordering=3, is_main=False))
    product.images.append(ProductImage(url="https://cdn.example/ok%2Fpath.jpg", ordering=4, is_main=False))
    db_session.commit()

    body = client.get(f"/api/v1/products/{product.id}").json()
    assert [img["url"] for img in body["images"]] == [
        "https://cdn.example/ok.jpg",
        "https://cdn.example/ok%2Fpath.jpg",
    ]
    assert body["images"][0]["ordering"] == 0
    assert body["images"][0]["is_main"] is True


def test_relative_image_url_resolved_with_media_base(client, product_card_data, db_session, monkeypatch):
    from app.models import ProductImage

    monkeypatch.setattr(settings, "b2b_public_media_base_url", "https://media.example")
    product = product_card_data["base_product"]
    product.images.clear()
    product.images.append(ProductImage(url="/s3/phone.jpg", ordering=0, is_main=True))
    db_session.commit()

    body = client.get(f"/api/v1/products/{product.id}").json()
    assert body["images"][0]["url"] == "https://media.example/s3/phone.jpg"


def test_image_urls_outside_ascii_rfc3986_are_dropped(client, product_card_data, db_session):
    """RFC 3986 URI is ASCII-only: Unicode digits in the port, non-ASCII host/path, bad IPv6 → not exposed."""
    from app.models import ProductImage

    product = product_card_data["base_product"]
    product.images.clear()
    bad = [
        "https://cdn.example:٨٠/a.jpg",  # Arabic-Indic digits in the port
        "https://cdn.example:８０/a.jpg",  # fullwidth digits in the port
        "https://cdn.example/фото.jpg",  # raw non-ASCII path
        "https://кдн.example/a.jpg",  # raw IDN host (must be punycode)
        "https://[zz::1]/a.jpg",  # not an IPv6 literal
        "https://user:pw@cdn.example/a.jpg",  # credentials never go to the storefront
        "https://cdn.example/a b.jpg",
    ]
    good = [
        "https://cdn.example:8443/a.jpg",
        "https://[::1]/a.jpg",
        "https://xn--d1acufc.example/a.jpg?x=1&y=%20#f",
    ]
    for i, url in enumerate(bad + good):
        product.images.append(ProductImage(url=url, ordering=i, is_main=i == 0))
    db_session.commit()

    body = client.get(f"/api/v1/products/{product.id}").json()
    assert [img["url"] for img in body["images"]] == good
